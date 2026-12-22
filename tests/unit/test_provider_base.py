import pytest

from common.providers.base import (
    FailureKind,
    ProviderError,
    classify_status,
    new_tool_call_id,
)


@pytest.mark.parametrize(
    ("status", "kind", "retry_same", "try_next", "breaker"),
    [
        (429, FailureKind.RATE_LIMITED, False, True, True),
        (500, FailureKind.RETRYABLE, True, True, True),
        (503, FailureKind.RETRYABLE, True, True, True),
        (408, FailureKind.TIMEOUT, False, True, True),
        (401, FailureKind.UNAVAILABLE, False, True, False),
        (404, FailureKind.UNAVAILABLE, False, True, False),
        (413, FailureKind.UNAVAILABLE, False, True, False),
        (400, FailureKind.CLIENT_ERROR, False, False, False),
        (422, FailureKind.CLIENT_ERROR, False, False, False),
    ],
)
def test_what_each_status_means_for_the_router(status, kind, retry_same, try_next, breaker):
    error = ProviderError(classify_status(status), "groq", "boom", status=status)
    assert error.kind is kind
    assert error.can_retry_same_provider is retry_same
    assert error.can_try_next_provider is try_next
    assert error.counts_for_breaker is breaker


def test_tool_ids_are_ours_and_unique():
    ids = {new_tool_call_id() for _ in range(100)}
    assert len(ids) == 100
    assert all(i.startswith("call_") for i in ids)
