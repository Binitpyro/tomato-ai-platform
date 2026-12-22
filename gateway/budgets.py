"""Monthly budgets in rupees and tokens, and the daily cap for all teams together.

Before the call, reserve() holds back what the answer could cost at most. After the last byte,
settle() replaces that with the real cost. Checking first and charging later would let parallel
requests through together, each of them seeing the same money.

Money in Redis is a whole number of millionths of a rupee.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal

from redis.asyncio import Redis

from common.db import redis_or_none
from common.errors import GatewayError
from common.pricing import ModelInfo
from common.trace import TraceEvent
from gateway.router import ASSUMED_OUTPUT_TOKENS, Call
from gateway.stream import TOTAL_TIMEOUT_S

MILLION = 1_000_000

# When a hold expires by itself, because the gateway that made it was killed. The router and then
# a slow reader can each take TOTAL_TIMEOUT_S, so this is a little longer than any request.
HOLD_S = 2 * TOTAL_TIMEOUT_S + 10

# Counted from the last charge. Longer than a month, so no counter disappears during its month.
KEEP_COUNTERS_S = 35 * 24 * 3600

# Redis runs a script in one piece, so two requests can never hold the same money.
# Lua counts in doubles. They are exact for whole numbers up to 9,000,000,000 rupees.
#
# KEYS: the team's holds, its money and its tokens charged this month, money of all teams today.
# ARGV: name and lifetime of the new hold, the cheapest and the dearest price, the tokens, both
#       budgets ('' means no cap), the daily cap.
# Returns: 'ok' and the money held, or which limit refused and what is left of it.
RESERVE = """
local id, hold_s = ARGV[1], tonumber(ARGV[2])
local cheapest, dearest, tokens = tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
local budget, token_budget, daily_cap = tonumber(ARGV[6]), tonumber(ARGV[7]), tonumber(ARGV[8])
local now = tonumber(redis.call('TIME')[1])

local function charged(key)
  return tonumber(redis.call('GET', key) or 0)
end

-- A hold is a field of the hash: "<expires at> <money> <tokens>".
local held, held_tokens = 0, 0
local holds = redis.call('HGETALL', KEYS[1])
for i = 1, #holds, 2 do
  local expires, money, count = string.match(holds[i + 1], '(%d+) (%d+) (%d+)')
  if tonumber(expires) <= now then
    redis.call('HDEL', KEYS[1], holds[i])
  else
    held, held_tokens = held + money, held_tokens + count
  end
end

local left = budget and budget - charged(KEYS[2]) - held
if left and (left <= 0 or cheapest > left) then
  return {'money', left}
end
local tokens_left = token_budget and token_budget - charged(KEYS[3]) - held_tokens
if tokens_left and tokens > tokens_left then
  return {'tokens', tokens_left}
end
if charged(KEYS[4]) >= daily_cap then
  return {'day', 0}
end

local hold = left and math.min(dearest, left) or dearest
redis.call('HSET', KEYS[1], id, string.format('%d %d %d', now + hold_s, hold, tokens))
redis.call('EXPIRE', KEYS[1], hold_s)
return {'ok', hold}
"""


async def reserve(
    redis: Redis, call: Call, able: Iterable[ModelInfo], daily_cap_inr: float
) -> None:
    """Hold back the price of the longest answer, or refuse with a 429.

    It is the price of the dearest model that still fits. A model that could cost more may then
    not answer: call.max_cost_inr tells the router.
    """
    prices = [micro(call.worst_cost_inr(model)) for model in able]
    if not prices:
        return  # nobody can answer, and the router says why
    caller, req = call.caller, call.req
    output = (req.output_limit or ASSUMED_OUTPUT_TOKENS) * (req.n or 1)
    tokens = call.prompt_tokens + output
    # The graders' teams come from the hook. Our own teams must not be what blocks them.
    daily_cap = micro(daily_cap_inr) * (2 if caller.kind == "hook" else 1)
    budget, token_budget = caller.budget_inr_month, caller.budget_tokens_month

    keys = [f"held:{caller.team_id}", *counters(call.trace)]
    answer = await redis_or_none(
        redis.eval(
            RESERVE,
            len(keys),
            *keys,
            call.trace.trace_id,
            HOLD_S,
            min(prices),
            max(prices),
            tokens,
            "" if budget is None else micro(budget),
            "" if token_budget is None else token_budget,
            daily_cap,
        )
    )
    if answer is None:
        return  # Redis is away, so there is no limit
    result, amount = answer
    if result == "ok":
        call.max_cost_inr = Decimal(amount) / MILLION
        return

    today = call.trace.started_at
    tomorrow = today + timedelta(days=1)
    next_month = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    if result == "money":
        problem = (
            f"This team's budget is {rupees(micro(budget))} a month, and {rupees(amount)} of it is"
            f" free now. This request could cost {rupees(min(prices))}. {resets(next_month)}"
        )
    elif result == "tokens":
        problem = (
            f"This team's budget is {token_budget} tokens a month, and {max(amount, 0)} of them are"
            f" free now. This request could use {tokens}. {resets(next_month)}"
        )
    else:
        problem = f"All teams together have spent today's {rupees(daily_cap)}. {resets(tomorrow)}"
    raise GatewayError("budget_exceeded", problem)


async def settle(redis: Redis, trace: TraceEvent) -> None:
    """Give back what the request held, and charge what it really cost, in one atomic step.

    The hold has the name of the trace, so this also removes one that we never heard about, because
    Redis answered too late.
    """
    async with redis.pipeline(transaction=True) as step:
        step.hdel(f"held:{trace.team_id}", trace.trace_id)
        if trace.tokens_in or trace.tokens_out:  # without an answer there is nothing to pay
            spend, tokens, spend_today = counters(trace)
            step.incrby(spend, micro(trace.cost_inr))
            step.incrby(tokens, trace.tokens_in + trace.tokens_out)
            step.incrby(spend_today, micro(trace.cost_inr))
            for key in (spend, tokens, spend_today):
                step.expire(key, KEEP_COUNTERS_S)
        await redis_or_none(step.execute())


def counters(trace: TraceEvent) -> tuple[str, str, str]:
    """Money and tokens of the team this month, and money of all teams today.

    They follow the start of the request, which is in IST. So a request that runs over midnight is
    charged where it was reserved.
    """
    started = trace.started_at
    return (
        f"spend:{trace.team_id}:{started:%Y%m}",
        f"tok:{trace.team_id}:{started:%Y%m}",
        f"spend:day:{started:%Y%m%d}",
    )


def micro(amount: Decimal | float) -> int:
    """Rupees as a whole number of millionths. str() keeps a float like 0.1 exact."""
    return int(Decimal(str(amount)) * MILLION)


def rupees(amount: int) -> str:
    return f"₹{Decimal(max(amount, 0)) / MILLION:f}"


def resets(day: datetime) -> str:
    return f"It starts again on {day:%Y-%m-%d} at 00:00 IST."
