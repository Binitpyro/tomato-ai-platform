import httpx
import pytest

from gateway.providers import openai_wire


@pytest.fixture(autouse=True)
def network_that_respx_can_replace(request, monkeypatch):
    """respx plugs into httpx's own transport only. Ours is tested with real connections, in
    test_adapter_network.py, test_gateway_disconnect.py and everything that runs on the stack."""
    if hasattr(request.module, "respx"):
        monkeypatch.setattr(openai_wire, "AiohttpTransport", httpx.AsyncHTTPTransport)
