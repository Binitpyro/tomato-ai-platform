"""Fake Groq, Gemini, NVIDIA and OpenRouter, so everything runs with no keys and no internet.

A small service of its own: `uvicorn gateway.providers.mock:app`. CONTRACTS.md says how a test
steers it. Each provider shows the worst behaviour measured on any of its models, because an
adapter that copes with that copes with the rest.

The state is in memory, so run it with one worker.
"""

import asyncio
import hashlib
import json
import re
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from itertools import batched
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, model_validator

from common.schemas import SSE_DONE, ChatRequest

Provider = Literal["groq", "gemini", "nvidia", "openrouter"]
Fault = Literal["none", "429", "500", "401", "timeout", "slow_first_byte", "cut_stream", "no_usage"]

MODELS = {
    "groq": ["qwen/qwen3.8-27b", "openai/gpt-oss-20b"],
    "gemini": ["models/gemini-3.5-flash-lite", "models/gemini-3.1-flash-lite"],
    "nvidia": ["qwen/qwen4-35b-a3b", "nvidia/nemotron-3.5-lightning-30b-a3b"],
    "openrouter": ["google/gemma-4-31b-it:free", "nvidia/nemotron-3.5-lightning:free"],
}

# Gemini attaches a signature to every tool call and wants it back unchanged on the next turn.
# Google documents the second value for calls that another provider made.
SIGNATURE = "EqMBCqABAVjVB3us+mock/signature=="
SIGNATURE_PLACEHOLDER = "skip_thought_signature_validator"

# What a model would copy from the question into an argument: a redacted value or an order number.
COPYABLE = re.compile(r"\[\w+\]|[A-Z]+-\d+")


class Behaviour(BaseModel):
    """How a provider behaves from now on. A misspelt field is an error, not a silent no-op."""

    model_config = ConfigDict(extra="forbid")
    fault: Annotated[Fault, BeforeValidator(str)] = "none"  # so that 429 works as well as "429"
    count: int | None = Field(default=None, ge=1)  # after this many requests: healthy again
    retry_after: int | None = None
    delay_s: float = Field(default=0, ge=0)
    tokens: int | None = Field(default=None, ge=1)
    seconds: float = Field(default=0, ge=0)
    reply: str | None = None

    @model_validator(mode="after")
    def _slow_needs_a_delay(self) -> "Behaviour":
        if self.fault == "slow_first_byte" and not self.delay_s:
            raise ValueError("slow_first_byte needs delay_s")
        return self


class ConnectionCut(Exception):
    """Raised while a body is being sent: uvicorn logs it and drops the connection half-way."""


behaviours: dict[str, Behaviour] = {}
# "Every body it received", but a long load test must not fill the memory.
received: deque[dict[str, Any]] = deque(maxlen=10_000)

app = FastAPI(title="mock", docs_url=None, redoc_url=None, openapi_url=None)


# ---------------------------------------------------------------- what tests use


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"service": "mock", "status": "ok"}


@app.put("/_mock/{provider}")
async def set_behaviour(provider: Provider, behaviour: Behaviour) -> Behaviour:
    behaviours[provider] = behaviour
    return behaviour


@app.delete("/_mock")
async def reset() -> dict[str, str]:
    behaviours.clear()
    received.clear()
    return {"status": "ok"}


@app.get("/_mock/requests")
async def recorded_requests() -> list[dict[str, Any]]:
    return list(received)


def next_behaviour(provider: str) -> Behaviour:
    """The behaviour for one request. Each request uses up one of `count`."""
    behaviour = behaviours.get(provider) or Behaviour()
    if behaviour.count is not None:
        behaviour.count -= 1
        if behaviour.count == 0:
            del behaviours[provider]
    return behaviour


# ---------------------------------------------------------------- the providers


@app.get("/{provider}/v1/models")
async def models(provider: Provider) -> dict[str, Any]:
    return {"object": "list", "data": [{"id": m, "object": "model"} for m in MODELS[provider]]}


@app.post("/{provider}/v1/chat/completions")
async def chat(provider: Provider, request: Request) -> Response:
    body = await request.json()
    received.append({"provider": provider, "body": body})
    how = next_behaviour(provider)

    if how.fault == "timeout":
        while (await request.receive())["type"] != "http.disconnect":
            pass
        return Response()  # nobody is left to read it
    await asyncio.sleep(how.delay_s)
    if how.fault in ("401", "429", "500"):
        headers = {"Retry-After": str(how.retry_after)} if how.retry_after is not None else None
        return failure(provider, int(how.fault), f"Mock {provider} answers {how.fault}", headers)

    try:
        req = ChatRequest.model_validate(body)
    except ValidationError as exc:
        return failure(provider, 400, str(exc))
    if provider == "gemini" and lacks_signature(req):
        return failure(provider, 400, "Function call is missing a thought_signature")

    answer = write_answer(provider, req, how)
    cut = how.fault == "cut_stream"
    if req.stream:
        events = stream_events(provider, req.model, answer)
        if cut:
            events = events[: min(5, len(events) // 2)]
        return StreamingResponse(paced(events, how.seconds, cut), media_type="text/event-stream")
    whole = plain_body(provider, req.model, answer)
    if cut:
        half = json.dumps(whole)[:100]
        return StreamingResponse(paced([half], 0, cut), media_type="application/json")
    return JSONResponse(whole)


async def paced(
    events: list[str | dict[str, Any]], seconds: float, cut: bool
) -> AsyncIterator[str]:
    """Send the events evenly over `seconds`. The clock starts once, so delays do not add up."""
    clock = asyncio.get_running_loop().time
    start = clock()
    for number, event in enumerate(events):
        if seconds:
            await asyncio.sleep(start + seconds * number / len(events) - clock())
        # Encoding here, not all at once before the first byte, keeps 50 streams that start
        # together from waiting for each other.
        yield event if isinstance(event, str) else f"data: {json.dumps(event)}\n\n"
    if cut:
        raise ConnectionCut


def failure(
    provider: str, status: int, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    error = {"error": {"message": message, "type": "mock_error", "code": status}}
    # Google wraps its errors in a list, and an adapter must survive that too.
    return JSONResponse([error] if provider == "gemini" else error, status, headers)


def lacks_signature(req: ChatRequest) -> bool:
    for message in req.messages:
        for call in message.tool_calls or []:
            extra = (call.model_extra or {}).get("extra_content") or {}
            signature = extra.get("google", {}).get("thought_signature")
            if signature not in (SIGNATURE, SIGNATURE_PLACEHOLDER):
                return True
    return False


# ---------------------------------------------------------------- what to answer


@dataclass
class Answer:
    id: str
    pieces: list[str]  # the text, one token each; empty when tools are called
    calls: list[dict[str, Any]]
    finish: str
    prompt_tokens: int
    completion_tokens: int
    send_usage: bool

    def usage(self, sent: int | None = None) -> dict[str, Any]:
        """The usage field to merge into a body or chunk: nothing at all when it is left out."""
        if not self.send_usage:
            return {}
        completion = self.completion_tokens if sent is None else sent
        return {
            "usage": {
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": completion,
                "total_tokens": self.prompt_tokens + completion,
            }
        }


def write_answer(provider: str, req: ChatRequest, how: Behaviour) -> Answer:
    """Decide the answer. The same request always gets the same one, ids included."""
    request_text = req.model_dump_json()
    digest = hashlib.sha256(f"{provider}{request_text}".encode()).hexdigest()
    question = req.messages[-1]
    found = COPYABLE.search(question.text)
    word = found[0] if found else "text"

    calls: list[dict[str, Any]] = []
    if req.tools and question.role != "tool" and req.tool_choice != "none":
        # Call every tool the question names, else the first, so a test can ask for two calls.
        functions = [tool.function for tool in req.tools]
        named = [function for function in functions if function.name in question.text]
        for number, function in enumerate(named or functions[:1]):
            arguments = json.dumps(fill(function.parameters or {"type": "object"}, word))
            calls.append(
                {
                    "id": tool_call_id(provider, f"{digest}{number}"),
                    "type": "function",
                    "function": {"name": function.name, "arguments": arguments},
                }
            )

    pieces = [] if calls else write_text(req, how, word)
    finish = "tool_calls" if calls else "stop"
    # A real model obeys the caller's limit. `reply` is the exception: tests want it exactly.
    if req.output_limit and len(pieces) > req.output_limit and how.reply is None:
        pieces, finish = pieces[: req.output_limit], "length"

    arguments = "".join(call["function"]["arguments"] for call in calls)
    return Answer(
        id=digest[:24],
        pieces=pieces,
        calls=calls,
        finish=finish,
        # The extra 7 stands for the chat template: an estimate made from the text will not match.
        prompt_tokens=len(request_text) // 4 + 7,
        completion_tokens=len(pieces) + len(tokens_of(arguments)),
        send_usage=how.fault != "no_usage" and (not req.stream or req.wants_stream_usage),
    )


def write_text(req: ChatRequest, how: Behaviour, word: str) -> list[str]:
    wanted = req.response_format.type if req.response_format else "text"
    if how.reply is not None:
        return tokens_of(how.reply)
    if wanted == "json_schema":
        return tokens_of(json.dumps(fill(req.response_format.json_schema["schema"], word)))
    if wanted == "json_object":
        return tokens_of(json.dumps({"answer": word}))
    if how.tokens:
        return [f"word{number} " for number in range(1, how.tokens + 1)]
    # Repeating the question shows a test what the provider was really asked.
    return tokens_of(f"Mock answer to: {req.messages[-1].text}")


def tokens_of(text: str) -> list[str]:
    """Cut text into pieces of at most four letters, so `[PHONE_1]` is split as in real life."""
    return re.findall(r"\s*\S{1,4}|\s+", text)


def fill(schema: dict[str, Any], word: str) -> Any:
    """The simplest value that fits a JSON schema, with `word` for every free string.

    ponytail: no $ref, so nested Pydantic models do not work; follow "$defs" when a test needs it.
    """
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    for union in ("anyOf", "oneOf"):
        if union in schema:
            return fill(schema[union][0], word)
    kind = schema.get("type", "string")
    match kind[0] if isinstance(kind, list) else kind:
        case "object":
            return {name: fill(sub, word) for name, sub in schema.get("properties", {}).items()}
        case "array":
            return [fill(schema.get("items", {}), word)]
        case "integer" | "number":
            return schema.get("minimum", 1)
        case "boolean":
            return True
        case "null":
            return None
    return word


def tool_call_id(provider: str, seed: str) -> str:
    """Every provider has its own id style, and none of them is the gateway's."""
    code = hashlib.sha256(seed.encode()).hexdigest()
    return {
        "groq": code[:9],
        "gemini": f"call_{int(code[:16], 16)}",
        "nvidia": f"chatcmpl-tool-{code[:16]}",
        "openrouter": f"call-{code[:32]}",
    }[provider]


# ---------------------------------------------------------------- how each provider says it


def envelope(provider: str, model: str, answer: Answer, kind: str) -> dict[str, Any]:
    extra = {"groq": {"system_fingerprint": "fp_mock"}, "openrouter": {"provider": "Mock"}}
    return {
        "id": f"chatcmpl-{answer.id}",
        "object": kind,
        "created": int(time.time()),
        "model": model,
        **extra.get(provider, {}),
    }


def plain_body(provider: str, model: str, answer: Answer) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": "".join(answer.pieces) or None}
    choice = {"index": 0, "message": message, "finish_reason": answer.finish}
    more: dict[str, Any] = {}
    if answer.calls:
        message["tool_calls"] = answer.calls
    match provider:
        case "groq":
            message["reasoning"] = "Think first."
            more = {"x_groq": {"id": "req_mock"}, "usage_breakdown": None}
        case "gemini" if answer.calls:
            message["tool_calls"] = [signed(call) for call in answer.calls]
            choice["finish_reason"] = "stop"
        case "gemini":
            choice["message"] = signed(message)
        case "nvidia":
            message["refusal"] = None
        case "openrouter":
            choice["native_finish_reason"] = answer.finish
    return {
        **envelope(provider, model, answer, "chat.completion"),
        "choices": [choice],
        **more,
        **answer.usage(),
    }


def stream_events(provider: str, model: str, answer: Answer) -> list[str | dict[str, Any]]:
    """The whole stream in order: chunks as dicts, and as text what is not JSON."""
    build = {
        "groq": groq_chunks,
        "gemini": gemini_chunks,
        "nvidia": nvidia_chunks,
        "openrouter": openrouter_chunks,
    }[provider]
    base = envelope(provider, model, answer, "chat.completion.chunk")
    chunks = [base | part for part in build(answer)]
    # OpenRouter's documented keep-alive is a comment line.
    start = [": OPENROUTER PROCESSING\n\n"] if provider == "openrouter" else []
    return [*start, *chunks, SSE_DONE]


def signed(part: dict[str, Any]) -> dict[str, Any]:
    return {**part, "extra_content": {"google": {"thought_signature": SIGNATURE}}}


def chunk(delta: dict[str, Any], finish: str | None = None, **more: Any) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **more}


def groq_chunks(answer: Answer) -> list[dict[str, Any]]:
    """Reasoning in fields of its own, and the usage three times over."""
    usage = answer.usage()
    chunks = [
        chunk({"role": "assistant", "content": ""}, x_groq={"id": "req_mock"}),
        chunk({"reasoning": "Think first.", "channel": "analysis"}),
        *(chunk({"content": piece}) for piece in answer.pieces),
        *(chunk({"tool_calls": [{**call, "index": i}]}) for i, call in enumerate(answer.calls)),
        chunk({}, answer.finish, x_groq={"id": "req_mock", **usage}, **usage),
    ]
    return [*chunks, {"choices": [], **usage}] if usage else chunks


def gemini_chunks(answer: Answer) -> list[dict[str, Any]]:
    """Several tokens per chunk, a running usage in each, no index, and "stop" after a call."""
    chunks = []
    sent = 0
    for group in batched(answer.pieces, 4):
        sent += len(group)
        delta = {"role": "assistant", "content": "".join(group)}
        chunks.append({"choices": [{"index": 0, "delta": delta}], **answer.usage(sent)})
    for call in answer.calls:
        delta = {"role": "assistant", "tool_calls": [signed(call)]}
        chunks.append({"choices": [{"index": 0, "delta": delta}], **answer.usage()})
    finish = "stop" if answer.calls else answer.finish
    return [*chunks, chunk(signed({"role": "assistant"}), finish, **answer.usage())]


def nvidia_chunks(answer: Answer) -> list[dict[str, Any]]:
    """Tool arguments split over many deltas, and usage next to the last piece of content."""
    if not answer.calls:
        *first, last = answer.pieces or [""]
        chunks = [chunk({"role": "assistant", "content": piece}) for piece in first]
        return [*chunks, chunk({"content": last}, answer.finish, **answer.usage())]
    chunks = []
    for i, call in enumerate(answer.calls):
        start = {**call, "index": i, "function": {**call["function"], "arguments": ""}}
        chunks.append(chunk({"role": "assistant", "tool_calls": [start]}))
        for piece in tokens_of(call["function"]["arguments"]):
            rest = {"index": i, "function": {"arguments": piece}}
            chunks.append(chunk({"tool_calls": [rest]}))
    return [*chunks, chunk({}, answer.finish, **answer.usage())]


def openrouter_chunks(answer: Answer) -> list[dict[str, Any]]:
    """The finish reason twice, the second time with usage next to a choice that is not empty."""
    role = {"role": "assistant"}
    chunks = [chunk({**role, "content": piece}) for piece in answer.pieces]
    for i, call in enumerate(answer.calls):
        start = {**call, "index": i, "function": {**call["function"], "arguments": ""}}
        rest = {"index": i, "function": {"arguments": call["function"]["arguments"]}}
        for part in (start, rest):
            chunks.append(chunk({**role, "content": None, "tool_calls": [part]}))
    end = chunk({**role, "content": ""}, answer.finish)
    return [*chunks, end, {**end, **answer.usage()}]
