"""What Groq refuses. Source: https://console.groq.com/docs/openai, read 22 Dec 2026."""

from typing import Any

from common.providers.base import FailureKind, ProviderError
from common.schemas import ChatRequest
from gateway.providers.openai_wire import OpenAIAdapter


class GroqAdapter(OpenAIAdapter):
    unsupported = frozenset({"frequency_penalty", "presence_penalty"})
    provider_faults = (
        "HTTP 422",  # their error page: "semantic errors or model hallucinations"
        # The field that shows what their model wrote, in every 400 about it. It called, for
        # example, a tool that nobody offered: 8 of 9 times when the question speaks of "the tool".
        "failed_generation",
        # Codes of a 400, known from use but missing on that page.
        "tool_use_failed",
        "json_validate_failed",
        "model_decommissioned",
    )
    tools_or_format = True  # refused with a 400

    def body(self, req: ChatRequest) -> dict[str, Any]:
        if (req.n or 1) > 1:
            raise ProviderError(FailureKind.UNAVAILABLE, self.name, "supports only n = 1")
        body = super().body(req)
        for message in body["messages"]:
            message.pop("name", None)
        if body.get("response_format", {}).get("type", "text") != "text":
            # Not possible in a stream, so the answer comes in one piece.
            body["stream"] = False
            del body["stream_options"]
        return body
