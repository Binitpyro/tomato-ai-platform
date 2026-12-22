"""One trace event per request, and the queue that carries it off the hot path.

The path of an event: emit() -> this queue -> Redis Stream -> trace_worker -> Postgres.
"""

import asyncio
import json
import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Literal

from common.config import IST

TRACE_STREAM = "traces"
TRACE_GROUP = "trace_worker"


@dataclass
class Attempt:
    """One call to one provider.

    `outcome` is "ok", "chaos", a FailureKind value, or "cancelled" when the caller hung up before
    the provider wrote anything.
    """

    provider: str
    model: str
    outcome: str
    latency_ms: float
    status: int | None = None
    # Known for the answer that was used and for empty ones, which cost tokens too.
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass
class TraceEvent:
    """Field names match the columns of the `traces` table. Text fields hold redacted text only."""

    trace_id: str
    started_at: datetime
    team_id: int | None = None
    key_id: int | None = None
    session_id: str | None = None

    route: str | None = None
    requested_model: str | None = None
    provider: str | None = None
    model: str | None = None
    attempts: list[Attempt] = field(default_factory=list)
    fallback: bool = False
    cache_hit: bool = False
    prompt_version: str | None = None
    ab_arm: Literal["a", "b"] | None = None  # the arm it was given, not who answered in the end

    tokens_in: int = 0
    tokens_out: int = 0
    usage_estimated: bool = False  # True when the provider sent no usage and we counted
    cost_inr: Decimal = Decimal(0)
    saved_inr: Decimal = Decimal(0)  # what a cache hit would have cost

    latency_ms: float = 0.0
    ttfb_ms: float | None = None
    overhead_ms: float | None = None  # total time minus the time that provider calls were open

    status: Literal["ok", "error", "partial"] = "ok"  # partial: the stream broke after it began
    http_status: int = 200
    error_code: str | None = None
    repair_attempted: bool = False
    redacted_preview: str | None = None

    def to_json(self) -> str:
        data = asdict(self)
        data["started_at"] = self.started_at.isoformat()
        return json.dumps(data, default=str, ensure_ascii=False)  # default=str covers Decimal

    @classmethod
    def from_json(cls, text: str) -> "TraceEvent":
        data = json.loads(text)
        data["started_at"] = datetime.fromisoformat(data["started_at"])
        data["attempts"] = [Attempt(**attempt) for attempt in data["attempts"]]
        data["cost_inr"] = Decimal(data["cost_inr"])
        data["saved_inr"] = Decimal(data["saved_inr"])
        return cls(**data)


def new_trace(**known: object) -> TraceEvent:
    return TraceEvent(trace_id=secrets.token_hex(16), started_at=datetime.now(IST), **known)


def dropped_key() -> str:
    """Counts the events of one Indian day that got lost anywhere on their way."""
    return f"traces:dropped:{datetime.now(IST):%Y%m%d}"


class TraceQueue:
    """A bounded queue. When it is full, events are dropped and counted: requests never wait."""

    def __init__(self, max_events: int = 10_000) -> None:
        self._queue: asyncio.Queue[TraceEvent] = asyncio.Queue(max_events)
        self.dropped = 0

    def emit(self, event: TraceEvent) -> None:
        """Not async on purpose, so nothing on the hot path can end up waiting for it."""
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1

    async def next_batch(self, max_events: int = 100) -> list[TraceEvent]:
        """Wait for one event, then take whatever else is already there. Used by the flusher."""
        batch = [await self._queue.get()]
        while len(batch) < max_events and not self._queue.empty():
            batch.append(self._queue.get_nowait())
        return batch

    def __len__(self) -> int:
        return self._queue.qsize()


# One queue per process; every module of the gateway shares it.
trace_queue = TraceQueue()
emit = trace_queue.emit
