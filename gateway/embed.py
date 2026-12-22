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
TIME_LIMIT_S = 0.3
FIRST_TIME_LIMIT_S = 5

# One thread, so the model is loaded once and never takes more than one core. Work that is still
# waiting when its time is over leaves the queue again, so a rush cannot pile up in it.
_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="embed")


async def run[T](work: Callable[..., T | None], *args: Any) -> T | None:
    """Do work that needs embeddings, away from the event loop. None when that takes too long."""
    problem = "it took too long"
    try:
        limit_s = TIME_LIMIT_S if load.cache_info().currsize else FIRST_TIME_LIMIT_S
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
    return next(iter(load().embed([text])))


@lru_cache(maxsize=5000)
def embed_label(text: str) -> Any:
    """The same for short texts that come again with every request, such as the name of a topic."""
    return embed(text)
