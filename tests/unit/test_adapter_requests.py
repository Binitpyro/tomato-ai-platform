"""What the adapters send to the providers."""

import json

import httpx
import pytest
import respx
from pydantic import SecretStr

from common.config import Settings
from common.pricing import read_catalog
from common.providers.base import FailureKind, ProviderError
from common.schemas import ChatRequest
from gateway.providers import PROVIDERS, create_adapters
from gateway.providers.openai_wire import REASONING_OFF
from scripts.probe_providers import CANDIDATES

URL = "https://upstream.test/v1"
TOOL = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
SCHEMA = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}}}
HELLO = [{"role": "user", "content": "hi"}]


def body_for(provider: str, **fields) -> dict:
    """The JSON body this provider would get."""
    adapter = PROVIDERS[provider](provider, URL, "fake-key", ["m"])
    return adapter.body(ChatRequest(**{"model": "m", "messages": HELLO, **fields}))


def test_every_request_is_a_stream_with_usage():
    body = body_for("nvidia")
    assert body == {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
        "stream_options": {"include_usage": True},
    }


def test_what_the_caller_set_is_passed_on():
    options = {"temperature": 0.2, "top_p": 0.9, "seed": 7, "stop": ["x"], "tool_choice": "auto"}
    body = body_for("nvidia", tools=[TOOL], parallel_tool_calls=False, **options)
    assert body.items() >= options.items()
    assert body["tools"] == [TOOL]
    assert body["parallel_tool_calls"] is False


@pytest.mark.parametrize("name", ["max_tokens", "max_completion_tokens"])
def test_both_names_of_the_output_limit_become_max_tokens(name):
    body = body_for("nvidia", **{name: 9})
    assert body["max_tokens"] == 9
    assert "max_completion_tokens" not in body


def test_our_own_field_and_the_end_user_id_stay_here():
    body = body_for("nvidia", prompt={"id": "p"}, user="asha@example.com")
    assert not {"prompt", "user"} & set(body)


def test_an_empty_tool_list_is_not_sent():
    body = body_for("nvidia", tools=[], tool_choice="auto", parallel_tool_calls=True)
    assert not {"tools", "tool_choice", "parallel_tool_calls"} & set(body)


def conversation(**extra) -> list[dict]:
    """An earlier tool call, as clients send it back, and its result."""
    call = {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    return [
        {"role": "developer", "content": "be kind"},
        {"role": "assistant", "tool_calls": [{**call, **extra}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "42"},
    ]


def test_history_is_written_the_way_every_provider_accepts():
    messages = body_for("nvidia", messages=conversation(index=0))["messages"]
    assert messages[0]["role"] == "system"
    assert messages[1]["content"] is None
    assert "index" not in messages[1]["tool_calls"][0]  # left over from a stream
    assert messages[1]["tool_calls"][0]["id"] == messages[2]["tool_call_id"] == "call_1"


def test_reasoning_is_switched_off_as_the_probe_did():
    measured = {name: extra for models in CANDIDATES.values() for name, extra in models.items()}
    ours = {name for name, extra in REASONING_OFF.items() if measured.get(name) != extra}
    assert ours == {"gemma4:e4b"}  # runs on Ollama, which the probe does not call
    # Whatever the probe had to switch off for a model in our catalog, we switch off as well.
    for entry in read_catalog(Settings().model_catalog_path, 90):
        extra = measured.get(entry.provider_model)
        assert not extra or REASONING_OFF.get(entry.provider_model) == extra
        # The mock answers any name, so only this line notices a misspelt or untested model.
        assert entry.provider == "local" or entry.provider_model in CANDIDATES[entry.provider]
    assert body_for("groq", model="qwen/qwen3.8-27b")["reasoning_effort"] == "none"


# ---------------------------------------------------------------- Groq


def test_groq_gets_no_message_names_and_no_penalties():
    messages = [{"role": "user", "name": "asha", "content": "hi"}]
    body = body_for("groq", messages=messages, presence_penalty=1, frequency_penalty=1)
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert not {"presence_penalty", "frequency_penalty"} & set(body)


@pytest.mark.parametrize("response_format", [SCHEMA, {"type": "json_object"}])
def test_groq_is_not_asked_to_stream_json(response_format):
    body = body_for("groq", response_format=response_format, stream=True)
    assert body["stream"] is False
    assert "stream_options" not in body
    assert body_for("gemini", response_format=response_format)["stream"] is True


def test_groq_passes_on_what_it_cannot_do():
    with pytest.raises(ProviderError) as caught:
        body_for("groq", n=2)
    assert caught.value.kind is FailureKind.UNAVAILABLE


@pytest.mark.parametrize("provider", ["groq", "cloudflare"])
@pytest.mark.parametrize("response_format", [SCHEMA, {"type": "json_object"}])
def test_the_json_format_is_asked_for_in_words_when_there_are_tools(provider, response_format):
    body = body_for(provider, tools=[TOOL], response_format=response_format)
    assert "response_format" not in body
    assert body["stream"] is True and body["tools"] == [TOOL]
    rule, question = body["messages"]
    assert rule["role"] == "system" and '{"type": "object"}' in rule["content"]
    assert question == HELLO[0]


# ---------------------------------------------------------------- Gemini


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"extra_content": {}},
        {"extra_content": {"google": {"thought_signature": ""}}},
        {"extra_content": "nonsense"},
        {"extra_content": {"google": ["nonsense"]}},
    ],
)
def test_gemini_gets_the_placeholder_when_a_call_has_no_signature(extra):
    call = body_for("gemini", messages=conversation(**extra))["messages"][1]["tool_calls"][0]
    placeholder = {"google": {"thought_signature": "skip_thought_signature_validator"}}
    assert call["extra_content"] == placeholder


def test_gemini_gets_its_own_signature_back_unchanged():
    real = {"google": {"thought_signature": "EqQBCq"}}
    call = body_for("gemini", messages=conversation(extra_content=real))["messages"][1]
    assert call["tool_calls"][0]["extra_content"] == real


def test_other_providers_get_no_placeholder():
    call = body_for("groq", messages=conversation())["messages"][1]["tool_calls"][0]
    assert "extra_content" not in call


def test_gemini_is_spared_the_fields_it_does_not_document():
    fields = {"seed": 1, "presence_penalty": 1, "frequency_penalty": 1}
    body = body_for("gemini", tools=[TOOL], parallel_tool_calls=True, **fields)
    assert not {*fields, "parallel_tool_calls"} & set(body)


# ---------------------------------------------------------------- the adapters themselves


async def test_only_providers_with_a_key_are_on_and_each_gets_its_own_key():
    settings = Settings(
        groq_api_key="groq-key",
        groq_base_url="https://groq.test/openai/v1",
        gemini_api_key="  ",
    )
    adapters = create_adapters(settings, [])
    assert list(adapters) == ["groq"]
    with respx.mock:
        route = respx.post("https://groq.test/openai/v1/chat/completions")
        route.mock(return_value=httpx.Response(500))
        with pytest.raises(ProviderError):
            await adapters["groq"].complete(ChatRequest(model="m", messages=HELLO))
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer groq-key"
    assert json.loads(request.content)["model"] == "m"
    await adapters["groq"].aclose()


async def names_of(**settings) -> list[str]:
    adapters = create_adapters(Settings(**settings), [])
    for adapter in adapters.values():
        await adapter.aclose()
    return list(adapters)


@pytest.mark.parametrize("name", list(PROVIDERS))
async def test_a_provider_needs_both_a_key_and_an_address(name):
    key, base_url = {f"{name}_api_key": SecretStr("k")}, {f"{name}_base_url": URL}
    assert await names_of(**key, **base_url) == [name]
    assert await names_of(**base_url) == await names_of() == []
    assert await names_of(**key, **{f"{name}_base_url": " "}) == []


def test_the_local_model_does_not_reason():
    assert body_for("local", model="gemma4:e4b")["reasoning_effort"] == "none"
