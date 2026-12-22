"""The graders' chaos test: fail each provider by header, and every request must still succeed.

Needs no mock, so it also runs against a deployment with real providers.
"""

import pytest

from tests.grader.client import KINDS, chaos

pytestmark = pytest.mark.stack


@pytest.mark.parametrize("kind", KINDS)
def test_requests_succeed_while_each_provider_fails(gateway, kind):
    # One team and six calls per provider: failing them in turn opens every breaker of the team.
    team = gateway.new_team()
    problems = [
        f"{name} failing, call {number}: {problem}"
        for name in gateway.providers()
        for number in range(1, 7)
        if (problem := team.problem(kind, headers=chaos(name)))
    ]
    assert problems == []


def test_an_unknown_provider_name_changes_nothing(gateway):
    assert gateway.new_team().ask(headers=chaos("no-such-provider")).text
