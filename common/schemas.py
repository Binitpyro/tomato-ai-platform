"""OpenAI chat-completions request and response models.

Rules shared by everything we receive (OpenAIModel):
- Unknown fields are accepted and dropped, so a newer SDK never gets a 400 for an extra field.
- An explicit null means "not sent", because several SDKs send null for unset options.
"""

import json
import secrets
import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, FailFast, Field, model_serializer, model_validator

SSE_DONE = "data: [DONE]\n\n"

FinishReason = Literal["stop", "length", "tool_calls", "content_filter"]


class OpenAIModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def _null_means_not_sent(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if value is not None}
        return data


# ---------------------------------------------------------------- messages


class ContentPart(OpenAIModel):
    # Keep unknown fields here: an image part carries its data in one.
    model_config = ConfigDict(extra="allow")
    type: str
    text: str | None = None


class FunctionCall(OpenAIModel):
    name: str
    arguments: str = ""  # a JSON document as text, exactly as OpenAI sends it


class ToolCall(OpenAIModel):
    # Keep unknown fields here too: some providers attach data they need back on the next turn.
    model_config = ConfigDict(extra="allow")
    id: str
    type: Literal["function"] = "function"
    function: FunctionCall


class Message(OpenAIModel):
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | Annotated[list[ContentPart], FailFast()] | None = None
    name: str | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None

    @property
    def text(self) -> str:
        """The message as plain text, whether content came as a string or as a list of parts."""
        if isinstance(self.content, list):
            return "\n".join(part.text for part in self.content if part.text)
        return self.content or ""


# ---------------------------------------------------------------- request


class FunctionDefinition(OpenAIModel):
    name: str
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None


class Tool(OpenAIModel):
    type: Literal["function"] = "function"
    function: FunctionDefinition


class ResponseFormat(OpenAIModel):
    type: Literal["text", "json_object", "json_schema"]
    json_schema: dict[str, Any] | None = None  # {"name": ..., "schema": {...}, "strict": ...}

    @model_validator(mode="after")
    def _schema_is_present(self) -> "ResponseFormat":
        if self.type == "json_schema" and "schema" not in (self.json_schema or {}):
            raise ValueError("response_format json_schema needs json_schema.schema")
        return self


class StreamOptions(OpenAIModel):
    include_usage: bool = False


class PromptRef(OpenAIModel):
    """Gateway extension: use a prompt from the registry (`extra_body={"prompt": {...}}`)."""

    id: str
    variables: dict[str, Any] = Field(default_factory=dict)
    version: int | None = None
    label: str | None = None


class ChatRequest(OpenAIModel):
    model: str = "auto"
    # FailFast stops at the first bad message. Collecting the errors of a 2 MB body took 5 seconds.
    messages: Annotated[list[Message], FailFast()] = Field(default_factory=list)
    stream: bool = False
    stream_options: StreamOptions | None = None
    tools: list[Tool] | None = None
    tool_choice: str | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = None
    response_format: ResponseFormat | None = None
    temperature: float | None = None
    top_p: float | None = None
    # The upper limit is far above every model. It only keeps absurd numbers out of our sums.
    max_tokens: int | None = Field(default=None, ge=1, le=10_000_000)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=10_000_000)
    n: int | None = Field(default=None, ge=1, le=128)  # OpenAI's limits
    stop: str | list[str] | None = None
    seed: int | None = None
    presence_penalty: float | None = None
    frequency_penalty: float | None = None
    user: str | None = None
    prompt: PromptRef | None = None
    functions: list[Any] | None = None  # the old name of tools; declared only to refuse it

    @model_validator(mode="after")
    def _has_something_to_answer(self) -> "ChatRequest":
        if not self.messages and self.prompt is None:
            raise ValueError("messages must not be empty")
        if self.functions:  # dropped silently, the caller would get prose instead of a call
            raise ValueError("functions was replaced by tools, please send tools")
        return self

    @property
    def has_images(self) -> bool:
        contents = [m.content for m in self.messages if isinstance(m.content, list)]
        return any(part.type == "image_url" for parts in contents for part in parts)

    @property
    def output_limit(self) -> int | None:
        """The caller's output cap. OpenAI renamed max_tokens, and both names are in use."""
        return self.max_completion_tokens or self.max_tokens

    @property
    def wants_stream_usage(self) -> bool:
        """Only then may the usage chunk reach the caller: its empty `choices` list would break
        clients that read `chunk.choices[0]` without checking."""
        return bool(self.stream_options and self.stream_options.include_usage)


# ---------------------------------------------------------------- response

# Plain models, because we build these ourselves. The null rule above would run five times for every
# streamed chunk.


class Usage(OpenAIModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0  # includes hidden reasoning tokens when the provider bills them
    total_tokens: int = 0


class ResponseMessage(BaseModel):
    role: Literal["assistant"] = "assistant"
    content: str | None = None
    tool_calls: list[ToolCall] | None = None

    @model_serializer(mode="wrap")
    def _omit_missing_tool_calls(self, dump: Any) -> dict[str, Any]:
        # OpenAI always sends content, even as null, but leaves tool_calls out when there are none.
        data = dump(self)
        if self.tool_calls is None:
            data.pop("tool_calls", None)
        return data


class Choice(BaseModel):
    index: int = 0
    message: ResponseMessage
    finish_reason: FinishReason | None = None


class ChatResponse(BaseModel):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: list[Choice]
    usage: Usage | None = None


class FunctionDelta(BaseModel):
    name: str | None = None
    arguments: str | None = None


class ToolCallDelta(BaseModel):
    """A piece of a tool call. The first piece for an index carries id, type and name."""

    model_config = ConfigDict(extra="allow")
    index: int
    id: str | None = None
    type: Literal["function"] | None = None
    function: FunctionDelta | None = None


class Delta(BaseModel):
    role: Literal["assistant"] | None = None
    content: str | None = None
    tool_calls: list[ToolCallDelta] | None = None


class ChunkChoice(BaseModel):
    index: int = 0
    delta: Delta = Field(default_factory=Delta)
    finish_reason: FinishReason | None = None

    @model_serializer(mode="wrap")
    def _omit_missing_delta_fields(self, dump: Any) -> dict[str, Any]:
        # A delta holds only what changed, but finish_reason is always present, even as null.
        data = dump(self)
        data["delta"] = self.delta.model_dump(exclude_none=True)
        return data


class ChatChunk(BaseModel):
    id: str
    object: Literal["chat.completion.chunk"] = "chat.completion.chunk"
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: list[ChunkChoice] = Field(default_factory=list)
    usage: Usage | None = None

    @model_serializer(mode="wrap")
    def _omit_missing_usage(self, dump: Any) -> dict[str, Any]:
        data = dump(self)
        if self.usage is None:
            data.pop("usage", None)
        return data

    def sse(self) -> str:
        if len(self.choices) == 1 and self.usage is None:
            choice = self.choices[0]
            delta = choice.delta
            if delta.content and not (delta.role or delta.tool_calls or choice.finish_reason):
                # Nearly every chunk is a piece of text, and writing it like this takes a quarter of
                # the time. A test compares it with the general way below.
                return (
                    f'data: {{"id":{json.dumps(self.id)},"object":"{self.object}",'
                    f'"created":{self.created},"model":{json.dumps(self.model)},"choices":['
                    f'{{"index":{choice.index},"delta":{{"content":{json.dumps(delta.content)}}},'
                    '"finish_reason":null}]}\n\n'
                )
        return f"data: {self.model_dump_json()}\n\n"


def new_completion_id() -> str:
    return f"chatcmpl-{secrets.token_hex(12)}"
