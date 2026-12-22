"""Turns a text into a vector. The closer two vectors, the closer the meaning of the two texts.

The model runs in this process, on one processor core: about 15 ms for a few words and 1 ms more
for every further token.
"""

import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import cache, lru_cache
from typing import Any

import anyio

log = logging.getLogger(__name__)

MODEL = "BAAI/bge-small-en-v1.5"
# A request is never held up for longer than this. Loading the model takes about half a second,
# and the first request that needs it waits for that.
TIME_LIMIT_S = 1  # usually 20 ms. When it is over, a blocked topic gets through
FIRST_TIME_LIMIT_S = 5

# The vector of a text up to this length is remembered, because one request can need it three times:
# for its topic, to search the cache and to store the answer. The cache compares only such texts.
SHORT_CHARS = 200

# One thread, so the model is loaded once and never takes more than one core. Work that is still
# waiting when its time is over leaves the queue again, so a rush cannot pile up in it.
_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="embed")


async def run[T](
    work: Callable[..., T | None], *args: Any, limit_s: float | None = None
) -> T | None:
    """Do work that needs embeddings, away from the event loop. None when that takes too long."""
    problem = "it took too long"
    try:
        if not load.cache_info().currsize:
            limit_s = FIRST_TIME_LIMIT_S
        elif limit_s is None:
            limit_s = TIME_LIMIT_S
        with anyio.move_on_after(limit_s):
            return await asyncio.get_running_loop().run_in_executor(_thread, work, *args)
    except Exception as exc:  # only the type: the message could quote the text
        problem = type(exc).__name__
    log.warning("Going on without an embedding: %s", problem)
    return None


@cache
def load() -> Any | None:
    """The model, or None on a machine without it, such as a laptop outside Docker."""
    try:
        from fastembed import TextEmbedding  # only the gateway image has it

        return TextEmbedding(MODEL, threads=1, local_files_only=True)  # never a download
    except Exception as exc:
        log.warning("Going on without embeddings: no model (%s)", type(exc).__name__)
        return None


def embed(text: str) -> Any:
    """The vector of one text. It has the length 1, so `a @ b` is how similar two of them are."""
    return (_remembered if len(text) <= SHORT_CHARS else _compute)(load(), text)


def _compute(model: Any, text: str) -> Any:
    return next(iter(model.embed([text])))


_remembered = lru_cache(maxsize=1000)(_compute)


def vector(text: str) -> str | None:
    """The same, written as Postgres reads it, or None without a model. Slow: see run()."""
    return f"[{','.join(f'{number:.5f}' for number in embed(text))}]" if load() else None


@lru_cache(maxsize=5000)
def embed_label(text: str) -> Any:
    """The same for short texts that come again with every request, such as the name of a topic."""
    return embed(text)
