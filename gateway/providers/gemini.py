"""What Gemini needs: a thought signature on every earlier tool call.

Source: https://ai.google.dev/gemini-api/docs/thought-signatures, read 22 Dec 2026.
"""

from typing import Any

from common.schemas import ChatRequest
from gateway.providers.openai_wire import OpenAIAdapter

# Google's documented value for a call that Gemini did not make itself. Without any signature the
# whole conversation is refused with a 400, so falling back to Gemini would fail.
NO_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}


class GeminiAdapter(OpenAIAdapter):
    # Not mentioned in https://ai.google.dev/gemini-api/docs/openai.
    unsupported = frozenset(
        {"seed", "parallel_tool_calls", "frequency_penalty", "presence_penalty"}
    )
    # A 400 for a bad key or a blocked region is ours to solve. Known from use, not documented.
    provider_faults = ("API_KEY_INVALID", "API key", "FAILED_PRECONDITION")

    def body(self, req: ChatRequest) -> dict[str, Any]:
        body = super().body(req)
        for message in body["messages"]:
            for call in message.get("tool_calls", []):
                if not has_signature(call):
                    call["extra_content"] = NO_SIGNATURE
        return body


def has_signature(call: dict[str, Any]) -> bool:
    try:
        return bool(call["extra_content"]["google"]["thought_signature"])
    except (KeyError, TypeError):  # missing, or the caller sent another shape
        return False
