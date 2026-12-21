"""What the router may expect from every LLM provider."""

import secrets
from collections.abc import AsyncIterator, Callable, Sequence
from enum import StrEnum
from typing import Protocol

from common.schemas import ChatChunk, ChatRequest, ChatResponse, Message


class FailureKind(StrEnum):
    RATE_LIMITED = "rate_limited"  # 429: go to the next provider at once
    RETRYABLE = "retryable"  # 5xx or a dropped connection: worth one more try
    TIMEOUT = "timeout"  # too slow: go to the next provider
    UNAVAILABLE = "unavailable"  # this provider cannot serve it, another one may
    CLIENT_ERROR = "client_error"  # the request itself is wrong: tell the caller, no fallback


# A bad key (401, 403), no credit (402), a retired model (404) or a prompt too big for this
# provider's plan (413) is our problem with one provider, not a mistake by the caller.
_UNAVAILABLE_STATUSES = {401, 402, 403, 404, 413}

# Other 4xx never count: otherwise one team's bad requests could open the breaker for everyone.
_BREAKER_KINDS = {FailureKind.RATE_LIMITED, FailureKind.RETRYABLE, FailureKind.TIMEOUT}


def classify_status(status: int) -> FailureKind:
    if status == 429:
        return FailureKind.RATE_LIMITED
    if status == 408:
        return FailureKind.TIMEOUT
    if status >= 500:
        return FailureKind.RETRYABLE
    if status in _UNAVAILABLE_STATUSES:
        return FailureKind.UNAVAILABLE
    return FailureKind.CLIENT_ERROR


class ProviderError(Exception):
    """The only exception an adapter raises. `message` can reach the caller, so no secrets in it."""

    def __init__(
        self,
        kind: FailureKind,
        provider: str,
        message: str,
        status: int | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(f"{provider}: {kind}: {message}")
        self.kind = kind
        self.provider = provider
        self.message = message
        self.status = status
        self.retry_after_s = retry_after_s

    @property
    def can_retry_same_provider(self) -> bool:
        return self.kind is FailureKind.RETRYABLE

    @property
    def can_try_next_provider(self) -> bool:
        return self.kind is not FailureKind.CLIENT_ERROR

    @property
    def counts_for_breaker(self) -> bool:
        return self.kind in _BREAKER_KINDS


class ProviderAdapter(Protocol):
    """One LLM provider behind one interface.

    Every adapter must:
    1. Send `req.model` as given. The router has already set it to the provider's own model name.
    2. Drop what the provider rejects, including our own `prompt` field.
    3. Raise only ProviderError. A known provider-side 400, such as a tool call its model
       garbled, is UNAVAILABLE, so the router can try someone else.
    4. Report the provider's own token counts in `usage`: on the response, or on the last chunk
       of a stream. Leave it None when the provider sends none; the gateway then estimates.
    5. Give every tool call a gateway id from `new_tool_call_id()`. In a stream, the first delta
       of a call carries index, id, type and name; later deltas carry index and arguments only.
    6. Turn finish reasons into OpenAI's four values.
    7. Close the upstream connection when the caller stops reading the stream.

    Time limits are not an adapter's job: the router wraps each call in its model's own limit.
    """

    name: str
    models: Sequence[str]

    async def complete(self, req: ChatRequest) -> ChatResponse: ...

    # Not `async def`: implementations are async generators, and calling one returns the iterator.
    def stream(self, req: ChatRequest) -> AsyncIterator[ChatChunk]: ...


def new_tool_call_id() -> str:
    """Tool-call ids are ours, so a conversation can move to another provider mid-way."""
    return f"call_{secrets.token_hex(12)}"


def map_tool_ids(messages: list[Message], to_provider: Callable[[str], str]) -> list[Message]:
    """Copy the messages with every tool-call id passed through `to_provider`.

    `to_provider` must always give the same answer for the same id. A call and its result then
    still match, and nothing has to be stored between requests.
    """
    mapped = []
    for message in messages:
        changes: dict[str, object] = {}
        if message.tool_calls:
            changes["tool_calls"] = [
                call.model_copy(update={"id": to_provider(call.id)}) for call in message.tool_calls
            ]
        if message.tool_call_id:
            changes["tool_call_id"] = to_provider(message.tool_call_id)
        mapped.append(message.model_copy(update=changes))
    return mapped
