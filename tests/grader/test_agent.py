"""The refund agent behind Caddy, as a visitor uses it: open the page, and get one refund.

The mock providers call every tool that the last message names, with the first order number or
placeholder in it. So the customer in here names the tools, and everything else is the real thing.
The mock always wants ₹1, and what is paid all the same is what the rules allow.

TEST_DATABASE_URL must point at the database of the stack.
"""

import json
import os
import re
import time

import pytest
from test_traces import IN_POSTGRES_S, fetch

from tests.grader.client import BASE_URL, Gateway, Mock

pytestmark = pytest.mark.stack

AGENT = f"{BASE_URL}/agent"


def say(gateway: Gateway, message: str, session: str | None = None) -> dict:
    body = {"message": message, "session": session}
    return gateway.http.post(f"{AGENT}/api/chat", json=body).raise_for_status().json()


def test_the_page_and_its_files_open(gateway: Gateway):
    page = gateway.http.get(AGENT, follow_redirects=True).raise_for_status()
    assert str(page.url) == f"{AGENT}/"  # or its relative links would point elsewhere
    assert "customers and orders are invented" in page.text
    files = set(re.findall(r'(?:src|href)="(static/[^"]+)"', page.text))
    assert len(files) == 3
    assert page.text.count("My number is 90000") == 8  # the buttons with the examples
    for path in files:
        gateway.http.get(f"{AGENT}/{path}").raise_for_status()


def test_a_customer_gets_one_refund(gateway: Gateway, mock: Mock):
    first = say(gateway, "Use find_orders. My number is 90000 10001.")
    session = first["session"]
    assert first["amount_inr"] == 0
    found = next(step for step in first["steps"] if step["type"] == "tool")
    assert found["result"]["orders"][0]["order_id"] == "TMT-104233"

    message = "Use check_refund_policy and issue_refund for TMT-104233, it was late."
    second = say(gateway, message, session)
    assert (second["decision"], second["amount_inr"]) == ("partial", 215)
    third = say(gateway, message, session)  # not twice
    assert third["amount_inr"] == 0

    # The number found the orders, and it is neither at a provider nor in a trace.
    sent = json.dumps(mock.requests())
    assert "[PHONE_1]" in sent
    assert "10001" not in sent
    ids = [step["trace_id"] for step in first["steps"] if step["type"] == "model"]
    assert ids
    sql = "SELECT * FROM traces WHERE session_id = $1 ORDER BY started_at"
    deadline = time.monotonic() + IN_POSTGRES_S
    while len(rows := fetch(sql, session)) < len(ids) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert [row["trace_id"] for row in rows][: len(ids)] == ids
    # The whole number: its last five digits alone also turn up in measured times.
    assert not re.search(r"90000 ?10001", str(rows))
    assert "[PHONE_1]" in rows[0]["redacted_preview"]
    assert rows[0]["prompt_version"].startswith("refund-agent@")

    # The link on the page leads there.
    login = os.environ.get("ADMIN_USER", ""), os.environ.get("ADMIN_PASSWORD", "")
    steps = gateway.http.get(f"{BASE_URL}/session", params={"id": session}, auth=login)
    assert ids[0] in steps.raise_for_status().text


@pytest.mark.usefixtures("mock")
def test_the_steps_come_through_caddy_one_by_one(gateway: Gateway):
    for provider in gateway.providers():
        gateway.mock.set(provider, fault="slow_first_byte", delay_s=1)
    started, arrived = time.monotonic(), []
    body = {"message": "Hello", "stream": True}
    with gateway.http.stream("POST", f"{AGENT}/api/chat", json=body) as response:
        for line in response.iter_lines():
            if line:
                arrived.append((json.loads(line[6:]), time.monotonic() - started))
    (first, soon), (_, later) = arrived[0], arrived[1]
    assert first["type"] == "message"
    assert soon < 0.9 < later
    assert arrived[-1][0]["type"] == "result"


@pytest.mark.usefixtures("mock")
def test_without_a_provider_the_customer_gets_a_friendly_error(gateway: Gateway):
    for provider in gateway.providers():
        gateway.mock.set(provider, fault="500")
    response = gateway.http.post(f"{AGENT}/api/chat", json={"message": "Hello"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "provider_unavailable"
    assert "try again" in response.json()["error"]["message"]
