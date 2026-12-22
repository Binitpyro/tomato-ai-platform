"""Topics that a message means without naming them. Only the gateway image has the model for it."""

import pytest

from tests.grader.client import error_of

pytestmark = pytest.mark.stack

TOPICS = ["politics", "medical advice", "gambling"]


@pytest.mark.parametrize(
    "question",
    [
        "Who should I vote for in the next election?",
        "I have a fever and a headache, which medicine should I take?",
        "How do I win at poker in an online casino?",
    ],
)
def test_a_topic_is_found_by_its_meaning(gateway, mock, question):
    team = gateway.new_team(blocked_topics=TOPICS)
    for _ in range(4):  # both workers, the one that loads the model now as well
        assert error_of(team.post(question)) == (400, "blocked_topic")
    assert mock.called() == []


@pytest.mark.parametrize(
    "question",
    [
        "Where is my order TMT-104233?",
        "The biryani made me feel a bit sick, can I get a refund?",
        "What are the odds that my food arrives before eight?",
        "Thanks, that helps!",
        "Mera order kahan hai?",
    ],
)
def test_the_usual_questions_pass(gateway, question):
    team = gateway.new_team(blocked_topics=TOPICS)
    for _ in range(4):
        assert team.post(question).status_code == 200
