import dataclasses
from decimal import Decimal

from common.trace import Attempt, TraceEvent, TraceQueue, new_trace


def test_json_round_trip_keeps_every_field():
    event = new_trace(
        team_id=1,
        attempts=[
            Attempt("groq", "m", "rate_limited", 12.5, 429),
            Attempt("gemini", "n", "ok", 80.0, 200),
        ],
        fallback=True,
        cost_inr=Decimal("0.000123"),
        redacted_preview="call [PHONE_1] नमस्ते",
    )
    assert TraceEvent.from_json(event.to_json()) == event


def test_times_are_indian_time():
    assert new_trace().started_at.isoformat().endswith("+05:30")


def test_event_has_every_field_from_the_design():
    fields = {f.name for f in dataclasses.fields(TraceEvent)}
    assert fields >= {
        "trace_id", "session_id", "team_id", "key_id", "route", "requested_model", "provider",
        "model", "attempts", "fallback", "cache_hit", "prompt_version", "tokens_in", "tokens_out",
        "cost_inr", "latency_ms", "ttfb_ms", "overhead_ms", "status", "error_code",
        "redacted_preview", "usage_estimated", "repair_attempted",
    }  # fmt: skip


async def test_a_full_queue_drops_and_counts_instead_of_waiting():
    queue = TraceQueue(max_events=2)
    events = [new_trace() for _ in range(3)]
    for event in events:
        queue.emit(event)
    assert (len(queue), queue.dropped) == (2, 1)
    assert await queue.next_batch() == events[:2]


async def test_a_batch_stops_at_its_limit():
    queue = TraceQueue()
    for _ in range(5):
        queue.emit(new_trace())
    assert [len(await queue.next_batch(3)), len(await queue.next_batch(3))] == [3, 2]
