"""Probe the LLM providers and print a table to choose models from.

Run from the repo root:
    uv run --env-file .env python -m scripts.probe_providers [--provider NAME] [--model ID ...]
    uv run --env-file .env python -m scripts.probe_providers --list

Each model gets at most six tiny chat calls: five tests and one retry after a 429.
The full detail is saved as JSON in notes/probe/, which is git-ignored.
"""

import argparse
import asyncio
import json
import re
import secrets
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
import jsonschema

from common.config import IST, REPO_ROOT, Settings, get_settings

OUT_DIR = REPO_ROOT / "notes" / "probe"

# Default models per provider, with the extra body fields that switch reasoning off or down.
# Reasoning delays the first token and spends output tokens. All sources read on 2026-12-22.
CANDIDATES: dict[str, dict[str, dict]] = {
    "groq": {
        # https://console.groq.com/docs/model/qwen/qwen3.8-27b (preview; "none" = no reasoning)
        "qwen/qwen3.8-27b": {"reasoning_effort": "none"},
        # https://console.groq.com/docs/model/openai/gpt-oss-20b (production; always reasons)
        "openai/gpt-oss-20b": {"reasoning_effort": "low"},
        # https://console.groq.com/docs/models (production; always reasons)
        "openai/gpt-oss-120b": {"reasoning_effort": "low"},
    },
    "gemini": {
        # Both think at the "minimal" level by default, and thinking cannot be switched off:
        # https://ai.google.dev/gemini-api/docs/thinking
        # https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite
        "gemini-3.5-flash-lite": {},
        # https://ai.google.dev/gemini-api/docs/pricing#gemini-3.1-flash-lite
        "gemini-3.1-flash-lite": {},
        # Open models on the same key, with a far larger free daily limit than Flash-Lite:
        # https://ai.google.dev/gemma/docs/core/gemma_on_gemini_api
        "gemma-4-31b-it": {},
        "gemma-4-26b-a4b-it": {},
    },
    # Prices and abilities: https://developers.cloudflare.com/workers-ai/models/
    "cloudflare": {
        "@cf/zai-org/glm-4.7-flash": {"chat_template_kwargs": {"enable_thinking": False}},
        "@cf/google/gemma-4-26b-a4b-it": {"chat_template_kwargs": {"enable_thinking": False}},
        "@cf/openai/gpt-oss-20b": {"reasoning_effort": "low"},
    },
    "nvidia": {
        # https://build.nvidia.com/nvidia/nemotron-3.5-lightning-30b-a3b/modelcard
        "nvidia/nemotron-3.5-lightning-30b-a3b": {
            "chat_template_kwargs": {"enable_thinking": False}
        },
        # https://build.nvidia.com/qwen/qwen4-35b-a3b/modelcard
        "qwen/qwen4-35b-a3b": {"chat_template_kwargs": {"enable_thinking": False}},
        # https://build.nvidia.com/thinkingmachines/inkling-2-mini/modelcard
        "thinkingmachines/inkling-2-mini": {"reasoning_effort": "none"},
    },
    "openrouter": {
        # https://openrouter.ai/api/v1/models lists all three and what each one supports.
        # https://openrouter.ai/google/gemma-4-31b-it:free (reasoning is off by default)
        "google/gemma-4-31b-it:free": {},
        # https://openrouter.ai/google/gemma-4-26b-a4b-it:free (reasoning is off by default)
        "google/gemma-4-26b-a4b-it:free": {},
        # https://openrouter.ai/nvidia/nemotron-3.5-lightning:free
        "nvidia/nemotron-3.5-lightning:free": {"reasoning": {"enabled": False}},
        # The next three have hosts of their own, so they do not fail together with NVIDIA or
        # Google. They always reason; "low" is the least they accept (openrouter.ai/api/v1/models).
        "z-ai/glm-5.3:free": {"reasoning": {"effort": "low"}},
        "prime-intellect/intellect-4:free": {"reasoning": {"effort": "low"}},
        "liquid/lfm-3-1.7b:free": {"reasoning": {"effort": "low"}},
    },
}

# Total time for one call. A model slower than this is no use to the gateway anyway.
CALL_TIMEOUT_S = 30
# Used when a 429 does not say how long to wait.
DEFAULT_RETRY_WAIT_S = 10
# A longer wait means a daily limit, so a retry in this run would be pointless.
MAX_RETRY_WAIT_S = 60
# A cap, not a target: the answers are a few words, but low-effort reasoning needs some room.
MAX_TOKENS = 256

STREAM = {"stream": True, "stream_options": {"include_usage": True}}
ORDER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_order_status",
        "description": "Look up the status of one order.",
        "parameters": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
        },
    },
}
ORDER_QUESTION = "What is the status of order TMT-104233? Use the tool."
# Stands in for the model's own tool call when it answered without calling the tool.
HANDMADE_CALL = {
    "type": "function",
    "function": {"name": "get_order_status", "arguments": '{"order_id": "TMT-104233"}'},
}
ORDER_SCHEMA = {
    "type": "object",
    "properties": {"order_id": {"type": "string"}, "shipped": {"type": "boolean"}},
    "required": ["order_id", "shipped"],
    "additionalProperties": False,
}


# --- Parsing: pure functions, no network ---


def redact(text: str, keys: Iterable[str]) -> str:
    """Remove every API key and bearer token from text that will be printed or saved."""
    for key in filter(None, keys):
        text = text.replace(key, "[redacted]")
    # Catches a token shown in another form. It stops at a backslash so that JSON stays valid.
    return re.sub(r"(?i)\b(bearer)\s+[^\s\\\"',}]+", r"\1 [redacted]", text)


def load_object(text: str) -> dict:
    """Parse a JSON object. Anything else, such as an HTML error page, becomes {}."""
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def listed_models(text: str) -> list[str]:
    """The model ids in a /models reply. Gemini writes them as models/<id>."""
    return sorted(model["id"].removeprefix("models/") for model in load_object(text)["data"])


def sse_data(line: str) -> str | None:
    """The payload of one SSE line, or None for blank lines and ": keep-alive" comments."""
    return line[5:].strip() if line.startswith("data:") else None


def limit_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Only the rate-limit and retry headers, whatever prefix the provider uses."""
    return {k: v for k, v in headers.items() if re.search(r"rate-?limit|retry-after", k, re.I)}


def retry_wait(headers: Mapping[str, str], body: str, now: datetime) -> float:
    """How many seconds a 429 asks us to wait."""
    after = headers.get("retry-after")
    if after is None:
        # Google APIs put the delay in the error body instead of in a header.
        in_body = re.search(r'"retryDelay":\s*"([\d.]+)s"', body)
        return float(in_body[1]) if in_body else DEFAULT_RETRY_WAIT_S
    try:
        return max(0.0, float(after))
    except ValueError:  # the header may also hold an HTTP date
        return max(0.0, (parsedate_to_datetime(after) - now).total_seconds())


def usage_adds_up(usage: Mapping) -> bool | None:
    """False when total_tokens hides extra (reasoning) tokens; None when a number is missing."""
    names = ("prompt_tokens", "completion_tokens", "total_tokens")
    prompt, completion, total = (usage.get(name) for name in names)
    if None in (prompt, completion, total):
        return None
    return prompt + completion == total


def id_format(call_id: str | None) -> str:
    """Describe the shape of a tool-call id, for example "call_ + 24 hex"."""
    if not call_id:
        return "no id"
    prefix, rest = re.fullmatch(r"((?:[A-Za-z]+[_-])*)(.*)", call_id, re.S).groups()
    if re.fullmatch(r"[0-9a-f]+", rest):
        kind = "hex"
    else:
        kind = "alnum" if rest.isalnum() else "mixed"
    return f"{prefix} + {len(rest)} {kind}" if prefix else f"{len(rest)} {kind}"


def key_paths(value: object, path: str) -> list[str]:
    """Dotted names of nested keys, for example extra_content.google.thought_signature."""
    if not isinstance(value, dict) or not value:
        return [path]
    return [name for key, inner in value.items() for name in key_paths(inner, f"{path}.{key}")]


def summarise_tool_calls(deltas: list[dict]) -> dict:
    """Rebuild streamed tool calls and describe how the provider cut them into deltas."""
    calls: dict[int, dict] = {}
    pieces: Counter[int] = Counter()
    extra_fields: set[str] = set()
    slot = 0
    for delta in deltas:
        function = delta.get("function") or {}
        if delta.get("index") is not None:
            slot = delta["index"]
        elif calls:
            # No index: a new id starts a new call, or a name does when there is no id either.
            call_id = delta.get("id")
            is_new = call_id != calls[slot].get("id") if call_id else bool(function.get("name"))
            slot = len(calls) if is_new else slot
        call = calls.setdefault(slot, {"function": {"name": "", "arguments": ""}})
        call["function"]["name"] = call["function"]["name"] or function.get("name") or ""
        call["function"]["arguments"] += function.get("arguments") or ""
        pieces[slot] += bool(function.get("arguments"))
        for name, value in delta.items():
            if name in ("id", "type"):
                call[name] = call.get(name) or value
            elif name not in ("index", "function"):
                # Kept on the call, because Gemini wants its thought signature sent back.
                call[name] = value
                extra_fields.update(key_paths(value, name))
    return {
        "calls": list(calls.values()),
        "deltas": len(deltas),
        "with_index": sum(delta.get("index") is not None for delta in deltas),
        "with_id": sum(bool(delta.get("id")) for delta in deltas),
        "with_type": sum(bool(delta.get("type")) for delta in deltas),
        "arguments": {0: "none", 1: "whole"}.get(max(pieces.values(), default=0), "split"),
        "id_formats": sorted({id_format(call.get("id")) for call in calls.values()}),
        "extra_fields": sorted(extra_fields),
    }


def summarise_stream(events: list[tuple[float, str]]) -> dict:
    """Describe a stream given as (seconds since the request was sent, SSE payload) pairs."""
    timed = [(at, load_object(data)) for at, data in events if data != "[DONE]"]
    chunks = [chunk for _, chunk in timed]
    text, first_content_s, finish_reason = "", None, None
    error = None if chunks else "the stream had no chunks"
    tool_deltas: list[dict] = []
    delta_fields: set[str] = set()
    for at, chunk in timed:
        # A provider can fail after its 200 was sent; the error then arrives as a chunk.
        if chunk.get("error") and not error:
            error = json.dumps(chunk["error"])
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content") and first_content_s is None:
                first_content_s = round(at, 3)
            text += delta.get("content") or ""
            tool_deltas += delta.get("tool_calls") or []
            delta_fields.update(name for name, value in delta.items() if value)
            finish_reason = choice.get("finish_reason") or finish_reason
    usage_at = [number for number, chunk in enumerate(chunks, start=1) if chunk.get("usage")]
    # When usage is repeated, the last one is the final count.
    usage_chunk = chunks[usage_at[-1] - 1] if usage_at else {}
    return {
        "error": error,
        "text": text,
        "finish_reason": finish_reason,
        "chunks": len(chunks),
        "first_content_s": first_content_s,
        "ends_with_done": bool(events) and events[-1][1] == "[DONE]",
        "usage": usage_chunk.get("usage"),
        "usage_in_chunks": usage_at,
        "usage_choices_empty": usage_chunk.get("choices") == [] if usage_at else None,
        "usage_adds_up": usage_adds_up(usage_chunk.get("usage") or {}),
        # Reasoning text shows up here, under a name that differs per provider.
        "extra_delta_fields": sorted(delta_fields - {"role", "content", "tool_calls"}),
        "tool_calls": summarise_tool_calls(tool_deltas),
    }


def summarise_answer(text: str) -> dict:
    """Describe a non-streamed chat reply."""
    body = load_object(text)
    if not body.get("choices"):
        return {"error": f"no choices in the reply: {text}"}
    choice = body["choices"][0]
    return {
        "error": None,
        "text": (choice.get("message") or {}).get("content") or "",
        "finish_reason": choice.get("finish_reason"),
        "usage": body.get("usage"),
        "usage_adds_up": usage_adds_up(body.get("usage") or {}),
    }


def schema_problem(text: str) -> str | None:
    """Why the text does not match ORDER_SCHEMA, or None when it does."""
    try:
        jsonschema.validate(json.loads(text), ORDER_SCHEMA)
    except ValueError:
        return f"not JSON: {text}"
    except jsonschema.ValidationError as exc:
        return exc.message
    return None


def foreign_id_messages(own_call: dict | None, foreign_id: str) -> list[dict]:
    """The second turn of the tool conversation, with only the tool-call id replaced.

    Every other field stays, so a rejection is about the id and not, for example, about a
    missing Gemini thought signature.
    """
    call = {"type": "function", **(own_call or HANDMADE_CALL), "id": foreign_id}
    return [
        {"role": "user", "content": ORDER_QUESTION},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": foreign_id, "content": '{"status": "shipped"}'},
    ]


# --- Output: pure functions that turn results into text ---

HEADINGS = (
    "PROVIDER|MODEL|PLAIN|USAGE|EMPTY|DONE|TTFT|SUM|IDX/ID/TYPE|ARGS|ID FORMAT|FINISH"
    "|FOREIGN ID|SCHEMA"
).split("|")
LEGEND = """\
USAGE: chunk(s) of the stream that carry usage, of how many    EMPTY: that chunk has choices: []
DONE: the stream ends with data: [DONE]    TTFT: seconds to the first content chunk
SUM: total_tokens = prompt + completion    IDX/ID/TYPE: tool-call deltas with each field, of all
ARGS: tool arguments arrive whole or split    FOREIGN ID: a tool-call id the provider did not create
SCHEMA: response_format json_schema"""


def verdict(test: dict | None, good: str) -> str:
    """One table cell for a call: it worked, the provider refused it, or it failed."""
    if test is None:
        return "-"
    if test["error"] is None:
        return good
    if test["status"] in (400, 404, 422):
        return "REJECTED"
    # A 200 with an error inside is still a failure, so it must not show as "200".
    return str(test["status"]) if (test["status"] or 0) >= 400 else "failed"


def yes_no(value: bool | None) -> str:
    return "-" if value is None else "yes" if value else "NO"


def table_row(provider: str, model: dict) -> list[str]:
    tests = model["tests"]
    stream, tools, schema = (tests.get(name) or {} for name in ("stream", "tools", "schema"))
    usage = "-"
    if stream.get("chunks"):
        # Some providers repeat usage in every chunk, so show only the first and the last.
        numbers = stream["usage_in_chunks"]
        ends = "-".join(str(number) for number in dict.fromkeys(numbers[:1] + numbers[-1:]))
        usage = f"{ends} of {stream['chunks']}" if numbers else "NO"
    ttft = stream.get("first_content_s")
    calls = tools.get("tool_calls") or {}
    counts, arguments, ids = verdict(tests.get("tools"), "NO CALL"), "-", "-"
    if calls.get("deltas"):
        counts = "{with_index}/{with_id}/{with_type} of {deltas}".format(**calls)
        arguments, ids = calls["arguments"], ", ".join(calls["id_formats"])
    return [
        provider,
        model["model"],
        verdict(tests.get("plain"), "ok"),
        usage,
        yes_no(stream.get("usage_choices_empty")),
        yes_no(stream.get("ends_with_done")),
        "-" if ttft is None else f"{ttft:.2f}",
        yes_no(stream.get("usage_adds_up")),
        counts,
        arguments,
        ids,
        tools.get("finish_reason") or "-",
        verdict(tests.get("foreign_id"), "accepted"),
        verdict(tests.get("schema"), "INVALID" if schema.get("schema_problem") else "valid"),
    ]


def format_table(rows: list[list[str]]) -> str:
    widths = [max(len(cell) for cell in column) for column in zip(*rows, strict=True)]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]
    return "\n".join([lines[0], "-" * len(lines[0]), *lines[1:]])


def shorten(text: str, limit: int = 300) -> str:
    """One line for the terminal. The JSON file keeps the full text."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:limit] + "..."


def model_notes(model: dict) -> list[str]:
    """What does not fit in the table: errors, extra fields, 429s and rate-limit headers."""
    tests = model["tests"]
    notes = [f"{name}: {shorten(test['error'])}" for name, test in tests.items() if test["error"]]
    if model["error"]:
        notes.append(f"probe stopped: {shorten(model['error'])}")
    if problem := tests.get("schema", {}).get("schema_problem"):
        notes.append(f"schema: {shorten(problem)}")
    if fields := tests.get("tools", {}).get("tool_calls", {}).get("extra_fields"):
        notes.append(f"extra fields on the tool call: {', '.join(fields)}")
    if tests.get("foreign_id", {}).get("handmade_call"):
        notes.append("foreign_id: sent a handmade tool call, as the model did not call the tool")
    if fields := {name for t in tests.values() for name in t.get("extra_delta_fields", [])}:
        notes.append(f"extra fields on the delta: {', '.join(sorted(fields))}")
    for hit in model["rate_limited"]:
        action = "retried" if hit["retried"] else "not retried"
        body = shorten(hit["body"])
        notes.append(f"429 on {hit['test']}, asked to wait {hit['wait_s']:g}s, {action}: {body}")
    # The headers barely change between calls, so the first set is enough here.
    if limits := next((test["limits"] for test in tests.values() if test.get("limits")), None):
        notes.append("limits: " + ", ".join(f"{name}={value}" for name, value in limits.items()))
    return notes


def format_report(providers: dict[str, dict]) -> str:
    rows, notes = [HEADINGS], []
    for name, provider in providers.items():
        if provider["error"]:
            notes.append(f"{name}: {shorten(provider['error'])}")
        for model_id in provider["not_listed"]:
            notes.append(f"{name}: skipped {model_id}, because /models does not list it")
        for model in provider["models"]:
            rows.append(table_row(name, model))
            notes += [f"{name} {model['model']}: {note}" for note in model_notes(model)]
    return "\n".join([format_table(rows), "", LEGEND, "", "Notes:", *(notes or ["none"])])


# --- Network ---


@dataclass
class Reply:
    status: int | None = None  # None when no HTTP reply arrived
    error: str | None = None
    text: str = ""
    events: list[tuple[float, str]] = field(default_factory=list)
    limits: dict[str, str] = field(default_factory=dict)
    seconds: float = 0.0


async def send(
    client: httpx.AsyncClient,
    clean: Callable[[str], str],
    method: str,
    path: str,
    body: dict | None = None,
) -> Reply:
    """Make one call. HTTP and network problems end up in Reply.error, not as an exception."""
    reply = Reply()
    start = time.perf_counter()
    try:
        # httpx timeouts restart with every byte, so a slow drip needs a limit on the whole call.
        async with (
            asyncio.timeout(CALL_TIMEOUT_S),
            client.stream(method, path, json=body) as response,
        ):
            reply.status = response.status_code
            reply.limits = limit_headers(response.headers)
            if response.is_success and body and body.get("stream"):
                async for line in response.aiter_lines():
                    data = sse_data(clean(line))
                    if data is not None:
                        reply.events.append((time.perf_counter() - start, data))
            else:
                await response.aread()
                # Redact here, before anything shortens the text and cuts a key in half.
                reply.text = clean(response.text)
                if not response.is_success:
                    reply.error = f"HTTP {reply.status}: {reply.text}"
    except (TimeoutError, httpx.TimeoutException):
        reply.error = f"no complete reply within {CALL_TIMEOUT_S}s"
    except httpx.HTTPError as exc:
        reply.error = clean(f"{type(exc).__name__}: {exc}")
    reply.seconds = round(time.perf_counter() - start, 3)
    return reply


class ModelProbe:
    """Runs the five tests on one model, which share one retry after a 429."""

    def __init__(
        self, client: httpx.AsyncClient, clean: Callable[[str], str], model: str, extra: dict
    ) -> None:
        self.client, self.clean, self.model, self.extra = client, clean, model, extra
        self.tests: dict[str, dict] = {}
        self.rate_limited: list[dict] = []
        self.chat_calls = 0

    async def chat(self, test: str, body: dict) -> Reply:
        """One chat call. A 429 is recorded together with what it asked for."""
        self.chat_calls += 1
        reply = await send(self.client, self.clean, "POST", "chat/completions", body)
        if reply.status == 429:
            self.rate_limited.append(
                {
                    "test": test,
                    "wait_s": retry_wait(reply.limits, reply.text, datetime.now(UTC)),
                    "retried": False,
                    "headers": reply.limits,
                    "body": reply.text,
                }
            )
        return reply

    async def ask(self, test: str, messages: list[dict], **fields: object) -> dict:
        """Run one test, retry it once after a 429, and store what came back."""
        if any(earlier["status"] == 429 for earlier in self.tests.values()):
            # Still limited after the retry: more calls would only eat into a small free quota.
            # Not stored, so the table shows "-" for a test that was never sent.
            return {"error": "not sent, the model is rate limited"}
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": MAX_TOKENS,
            **self.extra,
            **fields,
        }
        reply = await self.chat(test, body)
        # Only the first 429 of a model is retried, which keeps it at six calls.
        if reply.status == 429 and len(self.rate_limited) == 1:
            hit = self.rate_limited[0]
            if hit["wait_s"] <= MAX_RETRY_WAIT_S:
                hit["retried"] = True
                await asyncio.sleep(hit["wait_s"])
                reply = await self.chat(test, body)
        result = {
            "status": reply.status,
            "seconds": reply.seconds,
            "limits": reply.limits,
            "error": None,
        }
        # A stream that broke off halfway is still worth describing.
        if reply.events or (reply.error is None and fields.get("stream")):
            result |= {**summarise_stream(reply.events), "raw": [data for _, data in reply.events]}
        elif reply.error is None:
            result |= {**summarise_answer(reply.text), "raw": reply.text}
        result["error"] = reply.error or result["error"]
        self.tests[test] = result
        return result

    async def run_tests(self) -> None:
        plain = await self.ask("plain", [{"role": "user", "content": "Reply with the word pong."}])
        if plain["error"]:
            return  # the other calls would fail the same way and only spend quota

        await self.ask("stream", [{"role": "user", "content": "Count from 1 to 9."}], **STREAM)

        question = [{"role": "user", "content": ORDER_QUESTION}]
        tools = await self.ask("tools", question, tools=[ORDER_TOOL], **STREAM)

        own_calls = tools.get("tool_calls", {}).get("calls")
        # An id in OpenAI's style that this provider has never seen.
        foreign_id = f"call_{secrets.token_hex(12)}"
        messages = foreign_id_messages(own_calls[0] if own_calls else None, foreign_id)
        foreign = await self.ask("foreign_id", messages, tools=[ORDER_TOOL])
        foreign["handmade_call"] = not own_calls

        # The prompt does not ask for JSON, so valid JSON shows that the schema was applied.
        schema = await self.ask(
            "schema",
            [{"role": "user", "content": "Order TMT-104233 has shipped. Tell me about it."}],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "order", "strict": True, "schema": ORDER_SCHEMA},
            },
        )
        if schema["error"] is None:
            schema["schema_problem"] = schema_problem(schema["text"])

    async def run(self) -> dict:
        error = None
        try:
            await self.run_tests()
        except Exception as exc:  # an odd reply from one model must not stop the others
            error = self.clean(f"{type(exc).__name__}: {exc}")
        return {
            "model": self.model,
            "extra_body": self.extra,
            "error": error,
            "chat_calls": self.chat_calls,
            "rate_limited": self.rate_limited,
            "tests": self.tests,
        }


def api_key(settings: Settings, provider: str) -> str:
    return getattr(settings, f"{provider}_api_key").get_secret_value().strip()


async def probe_provider(
    settings: Settings, provider: str, wanted: list[str] | None, list_only: bool
) -> dict:
    """List a provider's models, then probe the wanted ones that it lists, one at a time."""
    result = {"error": None, "listed": [], "not_listed": [], "models": []}
    key = api_key(settings, provider)
    if not key:
        return {**result, "error": "no key"}
    all_keys = [api_key(settings, name) for name in CANDIDATES]
    # Cloudflare's address holds the account id, and its error texts may quote the address.
    all_keys += re.findall(r"/accounts/([^/]+)/", settings.cloudflare_base_url)

    def clean(text: str) -> str:
        return redact(text, all_keys)

    try:
        async with httpx.AsyncClient(
            base_url=getattr(settings, f"{provider}_base_url"),
            headers={"Authorization": f"Bearer {key}"},
            timeout=CALL_TIMEOUT_S,
        ) as client:
            if provider == "cloudflare":  # it has no /models
                result["listed"] = wanted or list(CANDIDATES[provider])
            else:
                reply = await send(client, clean, "GET", "models")
                if reply.error:
                    return {**result, "error": f"could not list models: {reply.error}"}
                result["listed"] = listed_models(reply.text)
            if list_only:
                return result
            for model in wanted or CANDIDATES[provider]:
                if model not in result["listed"]:
                    result["not_listed"].append(model)
                    continue
                print(f"probing {provider} {model}", file=sys.stderr)
                extra = CANDIDATES[provider].get(model, {})
                result["models"].append(await ModelProbe(client, clean, model, extra).run())
    except Exception as exc:  # one broken provider must not stop the others
        result["error"] = clean(f"{type(exc).__name__}: {exc}")
    return result


async def probe_all(
    settings: Settings, providers: list[str], wanted: list[str] | None, list_only: bool
) -> dict[str, dict]:
    """Providers run in parallel; inside one provider there is only one request at a time."""
    results = await asyncio.gather(
        *(probe_provider(settings, name, wanted, list_only) for name in providers)
    )
    return dict(zip(providers, results, strict=True))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Probe the LLM providers with a few tiny calls.")
    parser.add_argument("--provider", choices=list(CANDIDATES), help="probe only this provider")
    parser.add_argument("--model", nargs="+", metavar="ID", help="probe these ids instead")
    parser.add_argument("--list", action="store_true", help="only print the ids from /models")
    args = parser.parse_args(argv)

    settings = get_settings()
    names = [args.provider] if args.provider else list(CANDIDATES)
    started = datetime.now(IST)
    results = asyncio.run(probe_all(settings, names, args.model, args.list))

    # A Windows console may not know every character in a provider's error text.
    sys.stdout.reconfigure(errors="replace")
    if args.list:
        for name, provider in results.items():
            print(f"{name}: {provider['error'] or f'{len(provider["listed"])} models'}")
            for model in provider["listed"]:
                print(f"  {model}")
        return

    # Second net: whatever slipped past send() is still redacted before it is saved or printed.
    keys = [api_key(settings, name) for name in CANDIDATES]
    detail = {"started": started.isoformat(timespec="seconds"), "providers": results}
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"{started:%Y%m%d-%H%M%S}.json"
    path.write_text(redact(json.dumps(detail, indent=2), keys), encoding="utf-8")
    print(redact(format_report(results), keys))
    print(f"\nFull detail: {path}")


if __name__ == "__main__":
    main()
