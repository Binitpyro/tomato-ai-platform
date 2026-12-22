"""Token counts equal the provider's own, and streams arrive piece by piece through Caddy."""

import time
from itertools import pairwise

import pytest

from tests.grader.client import BASE_URL, chat_body, usage_in

pytestmark = pytest.mark.stack


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("provider", ["groq", "gemini", "nvidia", "openrouter"])
def test_usage_is_what_the_provider_reported(gateway, mock, provider, stream):
    fields = {"stream": True, "stream_options": {"include_usage": True}} if stream else {}
    response = gateway.new_team().post(headers=gateway.only(provider), **fields)
    [request] = mock.requests()
    assert request["provider"] == provider
    assert usage_in(response.text) == mock.reported_usage(request)


def test_streams_are_always_counted(gateway, mock):
    """Most callers never ask for usage. The gateway must still do so, or it charges a guess."""
    team = gateway.new_team()
    for name in gateway.providers():
        team.ask("stream", headers=gateway.only(name))
    asked = [request["body"].get("stream_options") for request in mock.requests()]
    assert asked == [{"include_usage": True}] * len(gateway.providers())


def test_a_stream_arrives_piece_by_piece(gateway, mock):
    """A proxy that buffers or compresses would deliver everything at the end, all at once."""
    for name in gateway.providers():
        mock.set(name, tokens=200, seconds=2)
    team = gateway.new_team()
    headers = {"Authorization": f"Bearer {team.api_key}"}
    url = f"{BASE_URL}/v1/chat/completions"
    start = time.monotonic()
    with gateway.http.stream("POST", url, json=chat_body(stream=True), headers=headers) as response:
        assert response.status_code == 200
        lines = response.iter_lines()
        times = [time.monotonic() - start for line in lines if '"content"' in line]
    assert len(times) >= 40
    assert times[0] < 1, "the first piece was held back"
    assert times[-1] - times[0] > 1.5, "everything came at once"
    assert max(later - earlier for earlier, later in pairwise(times)) < 0.5, "pieces came in lumps"
