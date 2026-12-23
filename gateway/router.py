"""Which model answers a request, and who takes over when it does not."""

import math
import random
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import cached_property

import anyio
from redis.asyncio import Redis
from starlette.datastructures import Headers

from common.errors import GatewayError
from common.pii import PrivateData
from common.pricing import ModelInfo, cost_inr
from common.providers.base import FailureKind, ProviderAdapter, ProviderError
from common.schemas import ChatRequest
from common.trace import Attempt, TraceEvent
from gateway.auth import Caller, Route
from gateway.breaker import MODEL_PAUSE_S, Memory, Seen, both_breakers, pause_after
from gateway.stream import TOTAL_TIMEOUT_S, ProviderAnswer, prompt_tokens

MAX_ATTEMPTS = 5
# With less time left than this, a healthy provider would only look like a slow one.
MIN_ATTEMPT_S = 1
RETRY_WAIT_S = (0.1, 0.3)  # random, so that many failed requests do not all come back at once
# For the policy "fastest", when a model has not answered anybody in the last hour.
UNKNOWN_FIRST_TEXT_MS = 1000
# How long we expect an answer to get when the caller sets no limit. Only prices use this number.
ASSUMED_OUTPUT_TOKENS = 2048
# A budget has to hold back enough. JSON full of digits has 2.2 times the tokens that we estimate,
# and one tool adds up to 210 that nobody sees (measured with all our models on 22 Dec 2026).
PROMPT_MARGIN, HIDDEN_TOKENS = Decimal("2.5"), 250


@dataclass
class Call:
    """One chat request on its way through the gateway."""

    req: ChatRequest
    caller: Caller
    headers: Headers
    trace: TraceEvent
    # What the budget holds back for this request. A model that could cost more may not answer.
    max_cost_inr: Decimal | None = None
    # The answer that has begun, for a caller who hangs up before the router returns it.
    answer: ProviderAnswer | None = None
    # The real values behind the placeholders in `req`. For the caller only, never for a log.
    private: PrivateData = field(default_factory=PrivateData, repr=False)
    # The stored prompt it used, as prompts.id. Promoting that prompt deletes its cached answers.
    prompt_id: int | None = None

    @cached_property
    def route(self) -> Route:
        """The route named in the header or as the model, or else the policy of the team."""
        routes, wanted = self.caller.routes, self.headers.get("x-tomato-route", "").strip()
        if wanted and wanted not in routes:
            known = ", ".join(sorted(routes))
            raise GatewayError("invalid_request", f"X-Tomato-Route: the routes are {known}")
        name = wanted or self.req.model  # any other model name is not a route, and that is fine
        if name in routes:
            self.trace.route = name
        return routes.get(name) or Route(self.caller.routing_policy, [])

    @cached_property  # so set `req` for good before the first use
    def prompt_tokens(self) -> int:
        return prompt_tokens(self.req)

    def names(self, model: ModelInfo) -> bool:
        """Whether exactly this model was asked for: by the caller, or by an A/B test."""
        return self.route.first == model.id or self.req.model in (model.id, model.provider_model)

    @cached_property
    def worst_tokens(self) -> tuple[int, int]:
        """Input and output of the longest answer the caller allows."""
        output = (self.req.output_limit or ASSUMED_OUTPUT_TOKENS) * (self.req.n or 1)
        return int(self.prompt_tokens * PROMPT_MARGIN) + HIDDEN_TOKENS, output

    def worst_cost_inr(self, model: ModelInfo) -> Decimal:
        return cost_inr(model, *self.worst_tokens)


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
        self._memory = Memory(redis, free_tier_limits)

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
        attempts = call.trace.attempts
        chaos = chaos_providers(call.headers)
        for name in self.providers():
            if name in chaos:  # all its models, so the trace names none
                attempts.append(Attempt(name, "*", "chaos", latency_ms=0.0))
        able = self.able(call)
        seen = await self._memory.look(call.trace, able)
        waiting = in_order(call, able, seen)
        # A model without quota is a 429 that we know of before we ask.
        failures = [no_quota(m, wait_s) for m in able if (wait_s := seen.no_quota_for_s.get(m.id))]
        best: ProviderAnswer | None = None
        retried: ModelInfo | None = None
        hurried: ModelInfo | None = None  # given up early, because others seemed to be left
        testing: str | None = None  # the provider that this request tests after a pause
        asked = 0
        while (waiting or hurried) and asked < MAX_ATTEMPTS:
            if not waiting:
                # The others could not help either. Often their free quota is gone, because many
                # requests came at once. A slow answer is better than none, so it gets more time.
                waiting, hurried = [hurried], None
            if deadline - anyio.current_time() < MIN_ATTEMPT_S:
                break
            if asked == MAX_ATTEMPTS - 1 and waiting[-1].last_resort:
                del waiting[:-1]  # the last attempt is always for it
            model = waiting.pop(0)
            if model.provider in seen.due:
                seen.due.remove(model.provider)
                if not await self._memory.may_test(call.trace, model.provider):
                    seen.open.add(model.provider)  # another request is testing it right now
                    waiting = to_the_back(call, [model, *waiting], seen)
                    continue
                testing = model.provider
            if wait_s := await self._memory.count_request(model):
                failures.append(no_quota(model, wait_s))
                if model.provider == testing:
                    testing = None
                    await self._give_back_test(call.trace, model.provider, seen)
                continue
            asked += 1
            req = call.req.model_copy(update={"model": model.provider_model})
            chunks = self._adapters[model.provider].stream(req)
            nobody_else = not waiting or asked == MAX_ATTEMPTS
            answer = ProviderAnswer(chunks, model, req, deadline, patient=nobody_else)
            attempts.append(answer.attempt)
            try:
                await answer.begin()
                call.answer = answer
                if whole:
                    await answer.read_to_end()
            except ProviderError as exc:
                call.answer = None
                if not exc.can_try_next_provider:
                    problem = f"{exc.provider} refused the request: {exc.message}"
                    raise GatewayError("invalid_request", problem) from None
                failures.append(exc)
                if exc.kind is FailureKind.TIMEOUT and not nobody_else:
                    hurried = model
                if answer.empty:
                    best = answer
                if answer.provider_failed:
                    # Now and not in record(): the next model's answer can stream for a minute, and
                    # until then all other requests would run into the same failure.
                    pause = pause_after(exc, was_retry=retried is model)
                    breaker = {f"cb:{model.provider}": "failed"}
                    await self._memory.report(call.trace, breaker, model, pause)
                elif model.provider == testing:
                    testing = None
                    await self._give_back_test(call.trace, model.provider, seen)
                if exc.can_retry_same_provider and not retried:
                    retried = model
                    waiting.insert(0, model)
                    await anyio.sleep(random.uniform(*RETRY_WAIT_S))  # noqa: S311 - no secret
            else:
                best = answer
                break
        if not best:
            raise all_failed(failures)
        call.trace.fallback = best.attempt.model != attempts[0].model
        return best

    async def shadow_answer(self, call: Call, model: ModelInfo) -> ProviderAnswer | None:
        """One attempt with a candidate that no customer sees, not read yet.

        None when half of its free quota is used, because the other half is for customers. The
        breakers never hear how it ended, or a bad candidate would change how customers are routed.
        """
        minute, day = (limit and limit // 2 for limit in (model.rpm_limit, model.rpd_limit))
        if await self._memory.count_request(replace(model, rpm_limit=minute, rpd_limit=day)):
            return None
        req = call.req.model_copy(update={"model": model.provider_model})
        chunks = self._adapters[model.provider].stream(req)
        return ProviderAnswer(chunks, model, req, anyio.current_time() + TOTAL_TIMEOUT_S)

    async def _give_back_test(self, trace: TraceEvent, provider: str, seen: Seen) -> None:
        """The test had no result, for example because the quota was gone. Let the next one test."""
        seen.due.add(provider)  # which can be this request with another model
        await self._memory.report(trace, dict.fromkeys(both_breakers(trace, provider), "unknown"))

    async def record(self, trace: TraceEvent, answer: ProviderAnswer | None) -> None:
        """After the last byte: tell the breakers how it ended. Never raises.

        The attempts that failed before this answer were reported at once, see answer().
        """
        if not trace.attempts:  # refused before it got here, for example for a bad key
            return
        # "unknown" gives back a test that this request won and did not finish. All other breakers
        # ignore it.
        learned = {}
        for name in self.providers():
            learned[f"cb:{name}"] = learned[f"cb:{trace.team_id}:{name}"] = "unknown"
        for attempt in trace.attempts:
            if attempt.outcome == "chaos":  # only for this team: the provider itself is fine
                learned[f"cb:{trace.team_id}:{attempt.provider}"] = "failed"
        if not answer:
            # Callers with a short time limit would never let a provider that hangs reach ours, and
            # so nobody would notice. It pauses the model, but it does not blame the provider.
            last, silent = self._models.get(trace.attempts[-1].model), None
            if last and trace.attempts[-1].outcome == "cancelled":
                if trace.attempts[-1].latency_ms >= last.first_byte_timeout_s * 1000 / 2:
                    silent = FailureKind.TIMEOUT.value, MODEL_PAUSE_S
            await self._memory.report(trace, learned, last, silent, always_ask=True)
            return
        provider, pause = answer.model.provider, None
        if answer.provider_failed:  # a stream that broke half-way
            learned[f"cb:{provider}"] = "failed"
            pause = pause_after(answer.error)
        elif not answer.error:
            learned[f"cb:{provider}"] = learned[f"cb:{trace.team_id}:{provider}"] = "ok"
        first_ms = answer.first_text_ms
        await self._memory.report(trace, learned, answer.model, pause, first_ms, always_ask=True)

    def able(self, call: Call) -> list[ModelInfo]:
        """The models that can serve this request, in no order. The budget looks at their prices.

        A request that no model can ever serve is a 400. The list is empty when the chaos header
        or the budget leaves nobody.
        """
        req = call.req
        models = self.models()
        if not models:
            raise GatewayError("provider_unavailable", "No model is switched on.")
        if call.route.models:
            models = [model for model in models if model.id in call.route.models]
            if not models:
                problem = "None of the models of this route is switched on."
                raise GatewayError("provider_unavailable", problem)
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


def in_order(call: Call, able: Iterable[ModelInfo], seen: Seen) -> list[ModelInfo]:
    """The models that may take this request, best first.

    CONTRACTS.md, "Order of candidates", explains the order.
    """

    def by_policy(model: ModelInfo) -> tuple:
        price = call.worst_cost_inr(model), model.id  # the id only decides between equal prices
        match call.route.policy:
            case "fastest":
                speed = seen.first_text_ms.get(model.id, UNKNOWN_FIRST_TEXT_MS)
                return not call.names(model), speed, *price
            case "best":
                return not call.names(model), -model.quality_score, *price
            case _:
                return not call.names(model), *price

    # False sorts before True, so a model that the caller names comes first.
    models = sorted((m for m in able if m.id not in seen.no_quota_for_s), key=by_policy)
    return to_the_back(call, spread(models), seen)


def to_the_back(call: Call, models: Iterable[ModelInfo], seen: Seen) -> list[ModelInfo]:
    """Move the models that are short of quota, down or a last resort behind the others."""

    def group(model: ModelInfo) -> tuple[int, int]:
        down, paused = model.provider in seen.open, model.id in seen.paused
        # A caller gets the model they name, but not a wait for a provider that is really down.
        if call.names(model) and not paused and not (down and model.provider in seen.failing):
            return 0, 0
        if model.last_resort:
            return 3, 0
        if down or paused:
            # When one slow model has opened the breaker, the provider's others go before it.
            return 2, int(paused)
        if model.id in seen.low_quota:
            return 1, -seen.low_quota[model.id]  # most requests left first
        return 0, 0

    ranked = sorted(models, key=group)  # inside a group, sorted() keeps the order
    # Among those that are down, again one per provider first, or a dead one takes all attempts.
    down = spread(model for model in ranked if group(model)[0] == 2)
    before = [model for model in ranked if group(model)[0] < 2]
    return before + down + [model for model in ranked if group(model)[0] > 2]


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


def no_quota(model: ModelInfo, wait_s: int) -> ProviderError:
    problem = f"the free quota of {model.id} is used up"
    return ProviderError(FailureKind.RATE_LIMITED, model.provider, problem, retry_after_s=wait_s)


def all_failed(failures: list[ProviderError]) -> GatewayError:
    if failures and all(exc.kind is FailureKind.RATE_LIMITED for exc in failures):
        waits = [exc.retry_after_s for exc in failures if exc.retry_after_s is not None]
        headers = {"retry-after": str(math.ceil(min(waits)))} if waits else {}
        message = "Every provider is rate limited at the moment."
        return GatewayError("rate_limit_exceeded", message, headers)
    details = "; ".join(f"{exc.provider}: {exc.message}" for exc in failures)
    return GatewayError("provider_unavailable", f"No provider could answer. {details}".strip())
