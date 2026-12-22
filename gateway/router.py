"""Which model answers a request, and who takes over when it does not."""

import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property

import anyio
from redis.asyncio import Redis
from starlette.datastructures import Headers

from common.errors import GatewayError
from common.pricing import ModelInfo, cost_inr
from common.providers.base import FailureKind, ProviderAdapter, ProviderError
from common.schemas import ChatRequest
from common.trace import Attempt, TraceEvent
from gateway.auth import Caller
from gateway.stream import TOTAL_TIMEOUT_S, ProviderAnswer, prompt_tokens

MAX_ATTEMPTS = 5
# With less time left than this, a healthy provider would only look like a slow one.
MIN_ATTEMPT_S = 1
# How long we expect an answer to get when the caller sets no limit. Only prices use this number.
ASSUMED_OUTPUT_TOKENS = 2048


@dataclass
class Call:
    """One chat request on its way through the gateway."""

    req: ChatRequest
    caller: Caller
    headers: Headers
    trace: TraceEvent
    # What the budget holds back for this request. A model that could cost more may not answer.
    max_cost_inr: Decimal | None = None

    @cached_property  # so set `req` for good before the first use
    def prompt_tokens(self) -> int:
        return prompt_tokens(self.req)

    def worst_cost_inr(self, model: ModelInfo) -> Decimal:
        """The price of the longest answer the caller allows."""
        output = (self.req.output_limit or ASSUMED_OUTPUT_TOKENS) * (self.req.n or 1)
        return cost_inr(model, self.prompt_tokens, output)


class Router:
    def __init__(
        self,
        models: Mapping[str, ModelInfo],
        adapters: Mapping[str, ProviderAdapter],
        redis: Redis,
        free_tier_limits: bool = True,
    ) -> None:
        self._models = models  # by our id, enabled ones only
        self._adapters = adapters  # by provider name, only providers that have a key
        self._redis = redis
        self._free_tier_limits = free_tier_limits

    def models(self) -> list[ModelInfo]:
        """The models that can be called right now."""
        return [model for model in self._models.values() if model.provider in self._adapters]

    def providers(self) -> list[str]:
        """The names that the chaos header accepts."""
        return sorted({model.provider for model in self.models()})

    async def answer(self, call: Call, whole: bool) -> ProviderAnswer:
        """Try the candidates in order until one works, and note every attempt in the trace.

        Returns as soon as an answer has begun. With `whole` it returns when the answer is
        complete, so even a provider that fails half-way can still be replaced. An empty answer is
        returned only when no candidate had a better one.
        """
        deadline = anyio.current_time() + TOTAL_TIMEOUT_S
        chaos = chaos_providers(call.headers)
        attempts = call.trace.attempts
        for name in self.providers():
            if name in chaos:  # all its models, so the trace names none
                attempts.append(Attempt(name, "*", "chaos", latency_ms=0.0))
        failures: list[ProviderError] = []
        best: ProviderAnswer | None = None
        order = self.candidates(call)
        if order and order[-1].last_resort:
            del order[MAX_ATTEMPTS - 1 : -1]  # keep the last attempt for it
        for model in order:
            left_s = deadline - anyio.current_time()
            if len(failures) == MAX_ATTEMPTS or left_s < MIN_ATTEMPT_S:
                break
            req = call.req.model_copy(update={"model": model.provider_model})
            chunks = self._adapters[model.provider].stream(req)
            answer = ProviderAnswer(chunks, model, req, deadline)
            attempts.append(answer.attempt)
            try:
                await answer.begin()
                if whole:
                    await answer.read_to_end()
            except ProviderError as exc:
                if not exc.can_try_next_provider:
                    problem = f"{exc.provider} refused the request: {exc.message}"
                    raise GatewayError("invalid_request", problem) from None
                failures.append(exc)
                if answer.empty:
                    best = answer
            else:
                best = answer
                break
        if not best:
            raise all_failed(failures)
        call.trace.fallback = best.attempt is not attempts[0]
        return best

    def able(self, call: Call) -> list[ModelInfo]:
        """The models that can serve this request, in no order. The budget looks at their prices.

        A request that no model can ever serve is a 400. The list is empty when the chaos header
        or the budget leaves nobody.
        """
        req = call.req
        models = self.models()
        if not models:
            raise GatewayError("provider_unavailable", "No model is switched on.")
        tokens = call.prompt_tokens + (req.output_limit or 0)
        needs_json = bool(req.response_format and req.response_format.type != "text")
        able = [
            model
            for model in models
            if (model.supports_tools or not req.tools)
            and (model.supports_json or not needs_json)
            and (model.supports_images or not req.has_images)
            and model.context_tokens >= tokens
        ]
        if not able:
            raise GatewayError(
                "invalid_request",
                f"No model can take this request of about {tokens} tokens"
                f" (tools: {yes_no(req.tools)}, JSON: {yes_no(needs_json)},"
                f" images: {yes_no(req.has_images)}).",
            )
        chaos = chaos_providers(call.headers)
        limit = call.max_cost_inr
        return [
            model
            for model in able
            if model.provider not in chaos
            and (limit is None or call.worst_cost_inr(model) <= limit)
        ]

    def candidates(self, call: Call) -> list[ModelInfo]:
        """The models that may take this request, best first.

        CONTRACTS.md, "Order of candidates", explains the order.
        """

        def named(model: ModelInfo) -> bool:
            return call.req.model in (model.id, model.provider_model)

        def last(model: ModelInfo) -> bool:
            return model.last_resort and not named(model)

        # False sorts before True, and sorted() keeps the order of all the others.
        able = sorted(self.able(call), key=lambda model: not named(model))
        return sorted(spread(able), key=last)


def yes_no(value: object) -> str:
    return "yes" if value else "no"


def spread(models: Iterable[ModelInfo]) -> list[ModelInfo]:
    """Take one model of every provider, then their second ones, and so on.

    Otherwise one failing provider with several models could use up all attempts.
    """
    seen: Counter[str] = Counter()
    ranked = []
    for model in models:
        ranked.append((seen[model.provider], model))
        seen[model.provider] += 1
    return [model for _, model in sorted(ranked, key=lambda pair: pair[0])]


def chaos_providers(headers: Headers) -> set[str]:
    """The names in `X-Tomato-Chaos: fail-provider=<name>`, whatever the case, spaces or commas.

    Words that are not a provider end up in the set too, where they do no harm.
    """
    text = ",".join(headers.getlist("x-tomato-chaos")).lower()
    _, found, names = text.partition("fail-provider")
    return set(re.findall(r"[a-z0-9]+", names)) if found else set()


def all_failed(failures: list[ProviderError]) -> GatewayError:
    if failures and all(exc.kind is FailureKind.RATE_LIMITED for exc in failures):
        waits = [exc.retry_after_s for exc in failures if exc.retry_after_s is not None]
        headers = {"retry-after": str(math.ceil(min(waits)))} if waits else {}
        message = "Every provider is rate limited at the moment."
        return GatewayError("rate_limit_exceeded", message, headers)
    details = "; ".join(f"{exc.provider}: {exc.message}" for exc in failures)
    return GatewayError("provider_unavailable", f"No provider could answer. {details}".strip())
