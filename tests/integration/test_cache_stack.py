"""Similar meaning with the real embedding model, which only the gateway image has."""

import time

import pytest

pytestmark = pytest.mark.stack

ASK = "How do I cancel my order?"


def is_hit(response) -> bool:
    assert response.status_code == 200, response.text
    return response.headers.get("x-tomato-cache") == "hit"


@pytest.mark.parametrize(
    ("first", "second", "hit"),
    [
        (ASK, "How can I cancel my order?", True),
        ("What is your refund policy?", "Can you tell me your refund policy?", True),
        ("What is the status of TMT-104233?", "Please tell me the status of TMT-104233", True),
        ("Where is my order TMT-104233?", "Please tell me where order TMT-104233 is.", False),
        ("Where is my order TMT-104233?", "Please tell me where order TMT-104323 is.", False),
        (ASK, "How do I confirm my order?", False),
        ("Does the customer pay the rider?", "Does the rider pay the customer?", False),
        ("मेरा ऑर्डर कहाँ है?", "मेरा रिफंड कहाँ है?", False),
    ],
)
def test_similar_questions(gateway, mock, first, second, hit):
    # On a busy PC the search can take longer than its limit, which is a miss. So a pair that must
    # be found gets three tries, each with a new team, because the second question is stored too.
    for wait_s in (0.5, 2, 4) if hit else (0.5,):
        team, other = gateway.new_team(), gateway.new_team()
        assert not is_hit(team.post(first))
        time.sleep(wait_s)  # the mock answers faster than the model reads, a real provider does not
        assert not is_hit(other.post(second))
        if found := is_hit(team.post(second)):
            break
    assert found is hit


def test_both_workers_find_every_answer_at_once(gateway, mock):
    team = gateway.new_team(rpm=1000)
    for number in range(40):
        body = {"content": f"What is {number} plus {number}?", "stream": number % 2 == 0}
        assert not is_hit(team.post(**body))
        assert is_hit(team.post(**body)), number
