"""An A/B test, votes and shadow traffic on the running stack, from the admin's form to the report.

Needs the login of the stack in ADMIN_USER and ADMIN_PASSWORD, as test_admin.py does.
"""

import time

import httpx

from tests.grader.client import BASE_URL, Gateway, Mock
from tests.grader.test_admin import Admin, login  # noqa: F401 - a fixture
from tests.grader.test_admin import pytestmark as pytestmark

A, B = "nvidia/nemotron-3.5-lightning", "gemini/gemini-3.5-flash-lite"
NEW = {"Cache-Control": "no-cache"}


class Experiment:
    """A team with a route that has only model A."""

    def __init__(self, http: httpx.Client, login: tuple[str, str]) -> None:  # noqa: F811
        self.admin = Admin(http, login)
        made = self.admin.call("POST", f"{self.admin.url}/routes", name="tried", models=[A])
        self.url = f"/api/experiments/{made['id']}"

    def report(self) -> dict:
        return self.admin.call("GET", self.url)

    def change(self, what: str, **body) -> None:
        self.admin.call("POST", f"{self.url}/{what}", version=self.report()["version"], **body)
        time.sleep(0.5)  # until all workers know

    def ask(self, content: str = "Hello", **fields) -> httpx.Response:
        return self.admin.team.post(content, model="tried", **{"headers": NEW, **fields})

    def wait_for(self, ready) -> dict:
        """The report as soon as it shows what we wait for. Traces take a second or two."""
        for _ in range(50):
            if ready(report := self.report()):
                return report
            time.sleep(0.2)
        raise AssertionError(report)


def test_an_ab_test_with_a_b_that_fails(gateway: Gateway, mock: Mock, http, login):  # noqa: F811
    experiment = Experiment(http, login)
    experiment.change("test", model=B, share_percent=50)
    first = {n: experiment.ask(user=f"customer {n}") for n in range(20)}
    asked = [answer.json()["model"] for answer in first.values()]
    assert set(asked) == {A, B}, "20 people in one arm happen once in 500,000 runs"
    again = [experiment.ask(user=f"customer {n}").json()["model"] for n in first]
    assert again == asked, "everybody keeps their model"

    mock.set("gemini", fault="500")
    saved = [experiment.ask(user=f"customer {n}") for n in first]
    assert {(answer.status_code, answer.json()["model"]) for answer in saved} == {(200, A)}

    for number, answer in first.items():
        vote = {"trace_id": answer.headers["x-request-id"], "score": 1 if number % 2 else -1}
        key = {"Authorization": f"Bearer {experiment.admin.team.api_key}"}
        assert http.post(f"{BASE_URL}/v1/feedback", json=vote, headers=key).status_code == 200
    strange = {"Authorization": f"Bearer {gateway.new_team().api_key}"}
    assert http.post(f"{BASE_URL}/v1/feedback", json=vote, headers=strange).status_code == 404

    def complete(report: dict) -> bool:
        test = report["test"]
        return test["a"]["requests"] + test["b"]["requests"] + test["skipped"] == 60

    test = experiment.wait_for(complete)["test"]
    # The router stops asking B once it has failed a few times.
    assert test["b"]["failed"] >= 1 and test["a"]["failed"] == 0
    assert test["b"]["requests"] == 2 * asked.count(B) + test["b"]["failed"]
    assert test["a"]["votes"] + test["b"]["votes"] == 20
    assert test["a"]["thumbs_up"] + test["b"]["thumbs_up"] == 10
    assert test["verdict"].startswith("Too early")


def test_shadow_traffic(gateway: Gateway, mock: Mock, http, login):  # noqa: F811
    experiment = Experiment(http, login)
    experiment.change("shadow", candidate=B, rate_percent=100)
    mock.set("gemini", fault="slow_first_byte", delay_s=2)
    started = time.monotonic()
    answer = experiment.ask("My number is 98765 43210. Where is my order?")
    assert time.monotonic() - started < 1.5, "the customer does not wait for the candidate"
    assert answer.json()["model"] == A and "98765 43210" in answer.text

    [result] = experiment.wait_for(lambda report: report["candidates"])["candidates"]
    assert (result["requests"], result["failed"], result["live_models"]) == (1, 0, [A])
    # Both mocks repeat the question, so the answers are equal.
    assert result["same"] == 1 and result["latency"][0] >= 2000 > result["live_latency"][0]
    [live, copy] = mock.requests()
    assert (live["provider"], copy["provider"]) == ("nvidia", "gemini")
    assert "43210" not in str(copy) and "[PHONE_1]" in str(copy)
