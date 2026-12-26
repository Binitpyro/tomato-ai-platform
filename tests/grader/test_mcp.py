"""The MCP server as an assistant uses it: the official client, through Caddy.

It needs the tokens of the stack in MCP_TOKEN and VIEWER_PASSWORD: "mock" and "look" with
docker-compose.mock.yml.
"""

import httpx
import pytest
from mcp import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from common.config import Settings
from tests.grader.client import BASE_URL, Gateway

pytestmark = pytest.mark.stack

URL = f"{BASE_URL}/mcp"


def headers(setting: str) -> dict[str, str]:
    token = getattr(Settings.from_env(), setting).get_secret_value()
    if not token:
        pytest.fail(f"Set {setting.upper()} to the one of the stack.", pytrace=False)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("setting", ["mcp_token", "viewer_password"])
async def test_an_assistant_can_ask_who_spent_the_most(gateway: Gateway, setting):
    assert gateway.new_team().post().status_code == 200
    async with create_mcp_http_client(headers=headers(setting)) as http:
        async with Client(streamable_http_client(URL, http_client=http)) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert set(tools) == {"spend_by_team", "health", "live_prompt", "eval_summary"}
            assert all(tool.description for tool in tools.values())
            spend = await client.call_tool("spend_by_team", {"first_day": "today"})
            assert not spend.is_error and "teams" in spend.structured_content
            wrong = await client.call_tool("spend_by_team", {"first_day": "someday"})
            assert wrong.is_error and "A day is" in wrong.content[0].text


@pytest.mark.parametrize("token", [None, "Bearer", "Bearer wrong", "Basic bW9jaw=="])
@pytest.mark.parametrize("path", ["", "/", "/anything"])
def test_strangers_get_nothing(http: httpx.Client, token, path):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    given = {"Authorization": token} if token else {}
    answer = http.post(URL + path, json=body, headers=given)
    assert answer.status_code == 401 and "spend" not in answer.text
