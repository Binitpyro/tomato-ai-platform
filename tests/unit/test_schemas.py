import json

import pytest
from pydantic import ValidationError

from common.schemas import (
    ChatChunk,
    ChatRequest,
    ChatResponse,
    Choice,
    ChunkChoice,
    Delta,
    ResponseMessage,
    Usage,
)

HI = [{"role": "user", "content": "hi"}]


def test_unknown_fields_and_nulls_are_ignored():
    req = ChatRequest.model_validate(
        {"model": "auto", "messages": HI, "tools": None, "stream": None, "logit_bias": {}, "x": 1}
    )
    assert req.tools is None
    assert req.stream is False
    assert not hasattr(req, "x")


def test_content_as_string_parts_or_null():
    req = ChatRequest.model_validate(
        {
            "messages": [
                {"role": "system", "content": "be brief"},
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                },
                {"role": "assistant", "content": None},
            ]
        }
    )
    assert [m.text for m in req.messages] == ["be brief", "a\nb", ""]


def test_image_part_keeps_its_data():
    part = {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}
    req = ChatRequest.model_validate({"messages": [{"role": "user", "content": [part]}]})
    assert req.messages[0].model_dump(exclude_none=True)["content"] == [part]


def test_tool_conversation_round_trip():
    call = {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": '{"a":1}'}}
    messages = [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "call_1", "content": "42"},
    ]
    req = ChatRequest.model_validate(
        {
            "messages": messages,
            "tools": [
                {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
            ],
            "tool_choice": {"type": "function", "function": {"name": "f"}},
        }
    )
    dumped = [m.model_dump(exclude_none=True) for m in req.messages]
    assert dumped == [{"role": "assistant", "tool_calls": [call]}, messages[1]]


def test_messages_may_be_empty_only_with_a_prompt():
    with pytest.raises(ValidationError):
        ChatRequest.model_validate({"messages": []})
    req = ChatRequest.model_validate({"messages": [], "prompt": {"id": "p", "variables": {"a": 1}}})
    assert req.prompt.variables == {"a": 1}


def test_json_schema_format_needs_a_schema():
    with pytest.raises(ValidationError):
        ChatRequest.model_validate({"messages": HI, "response_format": {"type": "json_schema"}})


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
def test_output_limit_reads_either_name(field):
    assert ChatRequest.model_validate({"messages": HI, field: 7}).output_limit == 7


def test_response_always_has_content_and_only_real_tool_calls():
    response = ChatResponse(
        id="chatcmpl-1",
        model="m",
        choices=[Choice(message=ResponseMessage(), finish_reason="stop")],
    )
    assert response.model_dump()["choices"][0]["message"] == {"role": "assistant", "content": None}


def test_chunk_sends_only_what_changed():
    chunk = ChatChunk(id="c", model="m", choices=[ChunkChoice(delta=Delta(content="hé"))])
    line = chunk.sse()
    assert line.startswith("data: {") and line.endswith("}\n\n")
    data = json.loads(line.removeprefix("data: "))
    assert data["choices"] == [{"index": 0, "delta": {"content": "hé"}, "finish_reason": None}]
    assert "usage" not in data


def test_usage_chunk_has_empty_choices():
    usage = Usage(prompt_tokens=1, completion_tokens=2, total_tokens=3)
    data = json.loads(ChatChunk(id="c", model="m", usage=usage).sse().removeprefix("data: "))
    assert data["choices"] == []
    assert data["usage"]["total_tokens"] == 3


def test_the_old_functions_field_is_refused_and_not_ignored():
    with pytest.raises(ValidationError, match="tools"):
        ChatRequest.model_validate({"messages": HI, "functions": [{"name": "f"}]})
    ChatRequest.model_validate({"messages": HI, "functions": None})


def test_a_long_list_of_bad_messages_is_refused_at_the_first_one():
    with pytest.raises(ValidationError) as caught:
        ChatRequest.model_validate({"messages": [{}] * 1000})
    assert caught.value.error_count() == 1


@pytest.mark.parametrize("text", ["hi", ' "quoted" \\ back', "line\nbreak\t\x00", "नमस्ते 🍅 \u2028"])
def test_the_fast_way_to_write_a_piece_of_text_gives_the_same(text):
    chunk = ChatChunk(
        id='c"1', model="groq/x", choices=[ChunkChoice(index=2, delta={"content": text})]
    )
    line = chunk.sse()
    assert line.startswith("data: {") and line.endswith("}\n\n") and line.count("\n") == 2
    assert json.loads(line[6:]) == json.loads(chunk.model_dump_json())


@pytest.mark.parametrize(
    "choice",
    [
        {"delta": {"role": "assistant", "content": "hi"}},
        {"delta": {"content": "hi"}, "finish_reason": "stop"},
        {"delta": {"content": "hi", "tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}},
        {"delta": {}, "finish_reason": "length"},
    ],
)
def test_a_chunk_with_more_than_text_keeps_everything(choice):
    chunk = ChatChunk(id="c", model="m", choices=[choice])
    assert json.loads(chunk.sse()[6:]) == json.loads(chunk.model_dump_json())
