"""Guardrails: personal data, blocked topics and JSON output.

main.py calls them in the order that CONTRACTS.md fixes: hide personal data, refuse blocked topics,
and after the answer check the JSON and give the personal data back.
"""

import json
import re
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator
from dataclasses import replace
from functools import lru_cache, partial
from itertools import islice
from typing import Any

import referencing.exceptions
from jsonschema import Draft202012Validator, ValidationError
from jsonschema.validators import extend
from pydantic_core import SchemaError, SchemaValidator, core_schema
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from common.errors import GatewayError
from common.pii import PrivateData, StreamRestorer, redact
from common.schemas import (
    ChatChunk,
    ChatRequest,
    ChatResponse,
    ChunkChoice,
    Delta,
    FunctionDelta,
    Message,
    ToolCallDelta,
)
from gateway import embed
from gateway.hooks import clean_text
from gateway.router import Call

# ---------------------------------------------------------------- personal data

PREVIEW_LENGTH = 200

# In a schema these hold rules and names of fields, not words or values. Changing them breaks it.
SCHEMA_RULES = {"pattern", "required", "$ref"}
# And these hold values, where a number can be somebody's phone. A "maximum" of 9999999999 is not.
SCHEMA_VALUES = {"enum", "const", "default", "examples"}
# Some providers force the model to obey these. It cannot write [PHONE_1] then, and invents ten
# digits. JsonCheck still checks them, with the real value.
TEXT_RULES = {"pattern", "format", "minLength", "maxLength"}
# Files, and data that a provider wants back unchanged.
OPAQUE = {"image_url", "data", "file_data", "file_id", "thought_signature"}


def hide_personal_data(call: Call) -> None:
    """Replace personal data in the request itself, so that nobody can read the original later.

    Not touched: pictures, ids, names of functions and fields.
    """
    req, private = call.req, call.private
    for message in req.messages:
        if isinstance(message.content, str):
            message.content = private.hide(message.content)
        else:
            for part in message.content or []:
                part.text = part.text and private.hide(part.text)
                # Such as the text of a refusal, or the name of a file.
                part.model_extra.update(hide_extra(part.model_extra, private))
        if message.name and private.hide(message.name) != message.name:
            message.name = None  # providers allow no brackets in here
        for tool_call in message.tool_calls or []:
            tool_call.function.arguments = private.hide_json(tool_call.function.arguments)
            tool_call.model_extra.update(hide_extra(tool_call.model_extra, private))
    for tool in req.tools or []:
        tool.function.description = hide_words(tool.function.description, private)
        tool.function.parameters = hide_words(tool.function.parameters, private)
    if req.response_format and req.response_format.json_schema:
        schema = req.response_format.json_schema
        name = {"name": schema["name"]} if "name" in schema else {}
        req.response_format.json_schema = hide_words(schema, private) | name
    req.stop = hide_words(req.stop, private)

    questions = [message.text for message in req.messages if message.role == "user"]
    if questions:
        call.trace.redacted_preview = clean_text(questions[-1][:PREVIEW_LENGTH])


def hide_words(data: Any, private: PrivateData) -> Any:
    """Hide in every text inside a schema: descriptions, examples and allowed values."""
    if isinstance(data, str):
        return private.hide(data)
    if isinstance(data, list):
        return [hide_words(value, private) for value in data]
    if isinstance(data, dict):
        hidden = {}
        for key, value in data.items():
            if isinstance(value, dict):  # also a field that the caller called "pattern"
                hidden[key] = hide_words(value, private)
            elif key in TEXT_RULES and private.found:
                continue
            elif key in SCHEMA_VALUES:
                hidden[key] = private.hide_data(value)
            else:
                hidden[key] = value if key in SCHEMA_RULES else hide_words(value, private)
        return hidden
    return data


def hide_extra(data: Any, private: PrivateData) -> Any:
    """Hide in fields that we do not know, at any depth, but not in files."""
    if isinstance(data, dict):
        return {
            key: value if key in OPAQUE else hide_extra(value, private)
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [hide_extra(value, private) for value in data]
    return private.hide_data(data)


def restore(response: ChatResponse, private: PrivateData) -> ChatResponse:
    """Give the real values back, in a complete answer. Only the caller may see the result."""
    for choice in response.choices:
        message = choice.message
        message.content = message.content and private.restore(message.content)
        for tool_call in message.tool_calls or []:
            tool_call.function.arguments = private.restore(tool_call.function.arguments)
    return response


class ChunkRestorer:
    """Gives the real values back in a stream, where one placeholder can span several chunks."""

    def __init__(self, private: PrivateData) -> None:
        # One for the text of each choice, and one for the arguments of each of its tool calls.
        self._restorers: defaultdict[tuple[int, int | None], StreamRestorer] = defaultdict(
            partial(StreamRestorer, private)
        )

    def feed(self, chunk: ChatChunk) -> list[ChatChunk]:
        """What to send in place of this chunk. Nothing, while a placeholder is incomplete."""
        choices = []
        for choice in chunk.choices:
            delta = self._restored(choice)
            if delta.role or delta.content or delta.tool_calls:
                choices.append(ChunkChoice(index=choice.index, delta=delta))
            if choice.finish_reason:  # after everything else, because many clients stop here
                choices.append(ChunkChoice(index=choice.index, finish_reason=choice.finish_reason))
        return [chunk.model_copy(update={"choices": [choice]}) for choice in choices]

    def _restored(self, choice: ChunkChoice) -> Delta:
        delta = choice.delta
        text = self._restorers[choice.index, None].feed(delta.content or "")
        calls = delta.tool_calls or []
        for call in calls:
            restorer = self._restorers[choice.index, call.index]
            call.function.arguments = restorer.feed(call.function.arguments or "")
        if choice.finish_reason:
            text += self._restorers[choice.index, None].flush()
            for (index, number), restorer in self._restorers.items():
                if index == choice.index and number is not None and (rest := restorer.flush()):
                    function = FunctionDelta(arguments=rest)
                    calls = [*calls, ToolCallDelta(index=number, function=function)]
        return Delta(role=delta.role, content=text or None, tool_calls=calls or None)


# ---------------------------------------------------------------- blocked topics

# A letter of a word. \w alone leaves out the vowel signs of Hindi.
LETTER = r"[\w\u0900-\u0963]"

# What people ask on a normal day. A message is about a topic when it is close to that topic, and
# closer than to all of these by at least TOPIC_LEAD. Closeness alone does not work: "Thanks, that
# helps!" is as close to "medical advice" as many a real medical question. Measured with
# scripts/calibrate_topics.py.
NORMAL_SUBJECTS = (
    *("food", "delivery", "payment", "refund", "restaurant", "customer support", "complaint"),
    *("greeting", "small talk", "general knowledge", "arithmetic", "writing", "software"),
    "business",
)
TOPIC_LEAD = 0.04
TOPIC_CLOSENESS = 0.55
# Reading more would take too long. The end, because that is where the question mostly is.
MEANING_CHARS = 300


async def refuse_blocked_topics(call: Call) -> None:
    """Raise a 400 when the user talks about a topic that the team has blocked.

    Only what users wrote counts. "Never discuss politics" in a system prompt, or an answer that
    declines to, would otherwise block the bot for good. The words are searched in every turn, or
    the last one could just say "answer my first question".
    """
    topics = tuple(topic for topic in call.caller.blocked_topics if topic.strip())
    texts = [message.text for message in call.req.messages if message.role == "user"]
    if not topics or not texts:
        return
    found = next((topic for text in texts if (topic := named_topic(text, topics))), None)
    if not found and texts[-1].strip():
        found = await embed.run(meant_topic, texts[-1][-MEANING_CHARS:], topics)
    if found:
        raise GatewayError("blocked_topic", f"This team does not allow the topic: {found}")


def named_topic(text: str, topics: Collection[str]) -> str | None:
    """The first topic whose words are in the text, as whole words."""
    text = text.lower()
    return next((topic for topic in topics if topic_pattern(topic).search(text)), None)


@lru_cache(maxsize=5000)
def topic_pattern(topic: str) -> re.Pattern[str]:
    """Finds "self-harm" in "Self  harm", but not "war" in "software" or "warranty"."""
    words = [re.escape(word) for word in re.findall(r"[^\s-]+", topic.lower())] or [
        re.escape(topic)
    ]
    # What stands before the first word is checked behind it, because a search for a pattern that
    # starts with plain letters is 100 times faster. 100 topics in 2 MB took 7 seconds otherwise.
    words[0] += f"(?<!{LETTER}{words[0]})"
    return re.compile(r"[\s-]+".join(words) + f"(?!{LETTER})")


def meant_topic(text: str, topics: Collection[str]) -> str | None:
    """The topic that the text is about, although it does not name it. Slow: see embed.run()."""
    if not embed.load():
        return None
    vector = embed.embed(text)
    normal = max(vector @ embed.embed_label(subject) for subject in NORMAL_SUBJECTS)
    closeness, topic = max((vector @ embed.embed_label(topic), topic) for topic in topics)
    is_meant = closeness >= TOPIC_CLOSENESS and closeness - normal >= TOPIC_LEAD
    return topic if is_meant else None


# ---------------------------------------------------------------- JSON output

# A larger one takes over a third of a second to check, and nobody else is served meanwhile.
MAX_SCHEMA_CHARS = 30_000
CHECK_LIMIT_S = 0.2
MAX_PROBLEM_CHARS = 500


class TooSlow(Exception):
    pass


class Deadline:
    """When the check that runs now must end. One is enough: a check never waits for anything, so
    two of them cannot run at the same time in one process."""

    at = 0.0


def limited(check: Callable) -> Callable:
    """A rule of a schema that gives up when the time is over.

    Thirty definitions that each refer twice to the next one are a small schema and a billion steps.
    """

    def check_in_time(*args: Any) -> Iterator[ValidationError] | None:
        if time.perf_counter() > Deadline.at:
            raise TooSlow
        return check(*args)

    return check_in_time


@lru_cache(maxsize=1000)
def safe_pattern(pattern: str) -> SchemaValidator | None:
    """A regular expression for pydantic's engine, or None if that one does not know it.

    In Python's engine, "^(a+)+$" and thirty letters take minutes, and nothing can stop it. This one
    takes the same short time for every letter. The price: it has no look-ahead.
    """
    try:
        return SchemaValidator(core_schema.str_schema(pattern=pattern))
    except SchemaError:
        return None


def check_pattern(_: Any, pattern: str, value: Any, __: Any) -> Iterator[ValidationError]:
    if isinstance(value, str) and (safe := safe_pattern(pattern)):
        if not safe.isinstance_python(value):
            yield ValidationError(f"{value!r} does not match {pattern!r}")


def check_unique(_: Any, unique: bool, value: Any, __: Any) -> Iterator[ValidationError]:
    """The library compares every item with every other one: half a second for 600 of them."""
    if unique and isinstance(value, list):
        if len({json.dumps(item, sort_keys=True) for item in value}) < len(value):
            yield ValidationError("the items are not all different")


OWN_RULES = {"pattern": check_pattern, "uniqueItems": check_unique}
RULES = Draft202012Validator.VALIDATORS | OWN_RULES
SafeValidator = extend(Draft202012Validator, {name: limited(rule) for name, rule in RULES.items()})


class JsonCheck:
    """Whether an answer is the JSON that the caller asked for.

    Create it before personal data is hidden, and check an answer after that data is back: a pattern
    or a list of allowed values fits only the real value, and that is what the caller will read.
    """

    def __init__(self, schema: Any) -> None:
        """Raises a 400 for a schema that is broken or could keep us busy for ever."""
        try:
            if len(json.dumps(schema)) > MAX_SCHEMA_CHARS:
                raise ValueError(f"it is longer than {MAX_SCHEMA_CHARS} characters")
            rules = Draft202012Validator(Draft202012Validator.META_SCHEMA)
            for error in rules.iter_errors(schema):
                raise ValueError(f"{error.json_path}: {error.message}")
            root = DRAFT202012.create_resource(schema)
            # An empty registry knows no way to fetch anything, so no address is ever opened.
            schema = checked_schema(schema, Registry().resolver_with_root(root))
            self._validator = SafeValidator(
                schema, registry=Registry(), format_checker=Draft202012Validator.FORMAT_CHECKER
            )
            self._errors({})  # finds a schema that refers to itself for ever
        except (ValueError, RecursionError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "it never ends"
            problem = f"response_format: the schema cannot be used: {redact(reason)}"
            raise GatewayError("invalid_request", problem[:MAX_PROBLEM_CHARS]) from None

    def bad_choice(self, response: ChatResponse, private: PrivateData) -> tuple[str, str] | None:
        """The text of the first choice that does not fit, and what is wrong with it.

        Also takes the code block away that some models put around their JSON, and turns a hidden
        number back into one: a model can only write the text "[PHONE_1]" where one belongs.
        """
        for choice in response.choices:
            if choice.message.tool_calls:  # the JSON comes after the tools have run
                continue
            text = choice.message.content = without_fence(choice.message.content or "")
            try:
                data = json.loads(text, parse_constant=refuse)
                problem = "; ".join(self._errors(data))
                if problem and private.found:
                    numbers = with_numbers(data, private)
                    if numbers != data and not self._errors(numbers):
                        choice.message.content = json.dumps(numbers, ensure_ascii=False)
                        continue
            except (ValueError, RecursionError) as exc:
                problem = f"it is not valid JSON ({exc})"
            if problem:
                return text, problem
        return None

    def _errors(self, data: Any) -> list[str]:
        Deadline.at = time.perf_counter() + CHECK_LIMIT_S
        try:
            errors = islice(self._validator.iter_errors(data), 3)
            return [f"{error.json_path}: {error.message}" for error in errors]
        except (TooSlow, referencing.exceptions.Unresolvable):
            problem = "response_format: the schema is too complicated to check an answer with it."
            raise GatewayError("invalid_request", problem) from None


def json_check(req: ChatRequest) -> JsonCheck | None:
    """The check for this request, or None when it did not ask for JSON."""
    wanted = req.response_format
    if not wanted or wanted.type == "text":
        return None
    if wanted.type == "json_object":
        return JsonCheck({"type": "object"})
    return JsonCheck(wanted.json_schema["schema"])


def checked_schema(schema: Any, resolver: Any) -> Any:
    """A copy without `$schema`, which could switch SafeValidator off. Raises ValueError for what
    we cannot check safely."""
    if isinstance(schema, list):
        return [checked_schema(value, resolver) for value in schema]
    if not isinstance(schema, dict):
        return schema
    if "patternProperties" in schema:  # the library runs these with Python's engine
        raise ValueError("patternProperties is not supported")
    for name in ("$ref", "$dynamicRef"):
        if isinstance(target := schema.get(name), str):
            # Not "#name": the library searches the whole schema for each of those.
            if target != "#" and not target.startswith("#/"):
                raise ValueError(f"{target!r} does not start with '#/'")
            try:
                found = resolver.lookup(target).contents
            except referencing.exceptions.Unresolvable:
                found = None
            if not isinstance(found, dict | bool):
                raise ValueError(f"{target!r} is not a definition inside this schema")
    if isinstance(pattern := schema.get("pattern"), str) and not safe_pattern(pattern):
        try:
            re.compile(pattern)  # a look-ahead, for example. We leave it to the caller to check.
        except re.error as exc:
            raise ValueError(f"the pattern {pattern!r} is broken: {exc}") from None
    return {
        key: checked_schema(value, resolver)
        for key, value in schema.items()
        if not (key == "$schema" and isinstance(value, str))
    }


def with_numbers(data: Any, private: PrivateData) -> Any:
    """A copy with a number in every place where a whole text is one of the hidden numbers."""
    if isinstance(data, dict):
        return {key: with_numbers(value, private) for key, value in data.items()}
    if isinstance(data, list):
        return [with_numbers(value, private) for value in data]
    return private.as_number(data) if isinstance(data, str) else data


def refuse(constant: str) -> None:
    raise ValueError(f"{constant} does not exist in JSON")  # but Python reads NaN and Infinity


def without_fence(text: str) -> str:
    """The text inside a Markdown code block, if the whole text is one."""
    text = text.strip()
    if len(text) >= 6 and text.startswith("```") and text.endswith("```"):
        text = text[3:-3].removeprefix("json").removeprefix("JSON").strip()
    return text


def repair_call(call: Call, bad: str, problem: str) -> Call:
    """The same request once more, with the bad answer and what is wrong with it."""
    correction = (
        f"This answer cannot be used: {problem}\n"
        "Send the corrected answer: only the JSON document, without a code block or other text."
    )
    messages = [
        *call.req.messages,
        # Hidden again, because the check needed the real values.
        Message(role="assistant", content=call.private.hide_again(bad) or "(empty)"),
        Message(role="user", content=correction),
    ]
    changes: dict[str, Any] = {"messages": messages}
    if call.req.tools:
        changes["tool_choice"] = "none"  # it had decided to answer, so it must not call one now
    return replace(call, req=call.req.model_copy(update=changes), max_cost_inr=None, answer=None)
