"""What Groq refuses. Source: https://console.groq.com/docs/openai, read 22 Dec 2026."""

from typing import Any

from common.providers.base import FailureKind, ProviderError
from common.schemas import ChatRequest
from gateway.providers.openai_wire import OpenAIAdapter


class GroqAdapter(OpenAIAdapter):
    unsupported = frozenset({"frequency_penalty", "presence_penalty"})
    provider_faults = (
        "HTTP 422",  # their error page: "semantic errors or model hallucinations"
        # Codes of a 400, known from use but missing on that page.
        "tool_use_failed",
        "json_validate_failed",
        "model_decommissioned",
    )

    def body(self, req: ChatRequest) -> dict[str, Any]:
        json_mode = req.response_format.type if req.response_format else "text"
        if (json_mode == "json_schema" and req.tools) or (req.n or 1) > 1:
            problem = "supports neither n > 1 nor a JSON schema together with tools"
            raise ProviderError(FailureKind.UNAVAILABLE, self.name, problem)
        body = super().body(req)
        for message in body["messages"]:
            message.pop("name", None)
        if json_mode != "text":  # not possible in a stream, so the answer comes in one piece
            body["stream"] = False
            del body["stream_options"]
        return body
