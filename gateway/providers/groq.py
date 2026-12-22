"""What Groq refuses. Source: https://console.groq.com/docs/openai, read 22 Dec 2026."""

import json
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
        if (req.n or 1) > 1:
            raise ProviderError(FailureKind.UNAVAILABLE, self.name, "supports only n = 1")
        body = super().body(req)
        for message in body["messages"]:
            message.pop("name", None)
        wanted = req.response_format
        if not wanted or wanted.type == "text":
            return body
        if req.tools:
            # Groq takes tools or a JSON format, not both. Agents send both on every step, so ask
            # for the format in words instead of failing.
            del body["response_format"]
            schema = json.dumps((wanted.json_schema or {}).get("schema", {"type": "object"}))
            rule = f"Your final answer must be only a JSON document that fits this schema: {schema}"
            body["messages"].insert(0, {"role": "system", "content": rule})
        else:  # not possible in a stream, so the answer comes in one piece
            body["stream"] = False
            del body["stream_options"]
        return body
