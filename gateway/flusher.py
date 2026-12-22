"""Carries finished traces from the queue of this process to the Redis Stream.

It works beside the requests, so none of them ever waits for it. When Redis is away, the queue
fills up, and then drops events and counts them.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

from common.config import IST
from common.trace import TRACE_STREAM, TraceEvent, TraceQueue, trace_queue

log = logging.getLogger(__name__)

# Turning one event into JSON takes about 0.05 ms, and open streams wait that long. A small batch
# and a pause after it keep that short, and still move 500 events a second per gateway worker.
BATCH = 50
PAUSE_S = 0.1
# How long to wait after Redis failed.
RETRY_S = 1
# An event takes about 1 KB, so this is about 50 MB of the 256 MB that Redis may use. The trace
# worker deletes what it has stored, so the stream is only this long after the worker was away.
STREAM_LENGTH = 50_000
# A deploy stops open requests after 8 s and kills the process after 10 s.
LAST_REQUESTS_S = 0.3  # for requests that were stopped just now to hand in their traces
LAST_SEND_S = 1.2


def dropped_key() -> str:
    """Counts the events of one Indian day that got lost anywhere on their way."""
    return f"traces:dropped:{datetime.now(IST):%Y%m%d}"


class Flusher:
    def __init__(self, redis: Redis, queue: TraceQueue) -> None:
        self._redis = redis
        self._queue = queue
        self._batch: list[TraceEvent] = []  # taken from the queue and not in Redis yet
        self._reported = queue.dropped  # what was dropped before is not news
        self._trimmed = 0  # events that the last send pushed out of a full stream

    async def run(self) -> None:
        while True:
            self._batch = self._batch or await self._queue.next_batch(BATCH)
            await asyncio.sleep(PAUSE_S if await self._send() else RETRY_S)

    async def finish(self) -> None:
        """Send what is left, once run() has been cancelled."""
        await asyncio.sleep(LAST_REQUESTS_S)
        with suppress(TimeoutError):
            async with asyncio.timeout(LAST_SEND_S):
                while self._batch or len(self._queue):
                    self._batch = self._batch or await self._queue.next_batch(BATCH)
                    if not await self._send():
                        break
        if left := len(self._batch) + len(self._queue):
            log.error("Stopped with %d traces that Redis did not take", left)

    async def _send(self) -> bool:
        """Append the batch in one step, so that a failure leaves nothing half-done.

        If only the answer of Redis got lost, the batch goes out twice. The trace worker stores
        every trace id once.
        """
        dropped = self._queue.dropped
        lost = dropped - self._reported + self._trimmed
        try:
            async with self._redis.pipeline(transaction=True) as step:
                for event in self._batch:
                    # Half of an emoji is legal in JSON but not in UTF-8. It becomes a "?".
                    step.xadd(TRACE_STREAM, {"event": event.to_json().encode(errors="replace")})
                if lost:
                    step.incrby(dropped_key(), lost)
                    step.expire(dropped_key(), 7 * 24 * 3600)
                # Apart from XADD, because this one says how many old events it removed.
                step.xtrim(TRACE_STREAM, maxlen=STREAM_LENGTH, approximate=True)
                *_, trimmed = await step.execute()
        except (RedisError, OSError) as exc:  # away, slow or full
            log.warning("Traces are waiting for Redis: %s", type(exc).__name__)
            return False
        self._batch = []
        self._reported, self._trimmed = dropped, trimmed
        return True


@asynccontextmanager
async def flushing(redis: Redis, queue: TraceQueue = trace_queue) -> AsyncIterator[None]:
    """Runs the flusher until the gateway stops."""
    flusher = Flusher(redis, queue)
    task = asyncio.create_task(flusher.run())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.wait([task])
        await flusher.finish()
