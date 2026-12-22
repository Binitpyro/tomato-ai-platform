"""Which requests may share an answer. What the cache does with a database: tests/integration."""

import pytest
from starlette.datastructures import Headers
from test_gateway_fakes import KEY_ROW, TOOL

from common.schemas import ChatRequest, ChatResponse
from common.trace import new_trace
from gateway import cache, embed, guard
from gateway.auth import Caller, Route
from gateway.router import Call

ASK = "How do I cancel order 1234?"
SYSTEM = {"role": "system", "content": "Be kind."}


def user(content) -> dict:
    return {"role": "user", "content": content}


def question(headers=None, team=None, **fields) -> cache.Question | None:
    body = {"messages": [SYSTEM, user(ASK)], **fields}
    caller = Caller(**{**KEY_ROW, **(team or {})})
    call = Call(ChatRequest(**body), caller, Headers(headers or {}), new_trace())
    guard.hide_personal_data(call)
    return cache.question_of(call)


# ---------------------------------------------------------------- never


PICTURE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
SOUND = {"type": "input_audio", "input_audio": {"data": "AAAA"}}
TEXT = {"type": "text", "text": ASK}


@pytest.mark.parametrize(
    "request_",
    [
        {"messages": [user("I am 9876543210")]},
        {"messages": [{"role": "system", "content": "Customer: a@example.com"}, user(ASK)]},
        {"headers": {"cache-control": "no-cache"}},
        {"headers": {"cache-control": "max-age=0, No-Store"}},
        {"headers": {"x-tomato-chaos": "fail-provider=groq"}},
        {"team": {"cache_enabled": False}},
        {"team": {"cache_ttl_s": 0}},
        {"n": 2},
        {"messages": [user([TEXT, PICTURE])]},
        {"messages": [user([TEXT, SOUND])]},
    ],
)
def test_never_reads_and_never_writes(request_):
    assert question(**request_) is None


@pytest.mark.parametrize(
    "request_",
    [
        {"n": 1},
        {"messages": [user([TEXT])]},
        {"headers": {"cache-control": "max-age=0"}},
        {"headers": {"x-tomato-chaos": ""}},
    ],
)
def test_everything_else_may_use_the_cache(request_):
    assert question(**request_) is not None


# ---------------------------------------------------------------- the two hashes


@pytest.mark.parametrize(
    "change",
    [
        {"model": "groq/gpt-oss-20b"},
        {"messages": [{"role": "system", "content": "Be rude."}, user(ASK)]},
        {"messages": [SYSTEM, user("Hi"), {"role": "assistant", "content": "Hi!"}, user(ASK)]},
        {"messages": [SYSTEM, {**user(ASK), "name": "asha"}]},
        {"tools": [TOOL]},
        {"tools": [TOOL], "tool_choice": "none"},
        {"parallel_tool_calls": False},
        {"response_format": {"type": "json_object"}},
        {"temperature": 0.5},
        {"top_p": 0.5},
        {"max_tokens": 5},
        {"max_completion_tokens": 5},
        {"stop": "x"},
        {"seed": 1},
        {"presence_penalty": 1},
        {"frequency_penalty": 1},
        {"team": {"team_id": 4}},
        {"team": {"routing_policy": "best"}},
        {"headers": {"x-tomato-route": "fastest"}},
    ],
)
def test_what_can_change_the_answer_changes_both_hashes(change):
    one, two = question(), question(**change)
    assert one.exact_hash != two.exact_hash
    assert one.context_hash and one.context_hash != two.context_hash


def test_what_cannot_change_the_answer_does_not():
    options = {"stream": True, "stream_options": {"include_usage": True}, "user": "asha"}
    assert question(**options) == question()
    fastest, spaced = (question({"x-tomato-route": name}) for name in ("fastest", " fastest "))
    before, after = (
        question({"x-tomato-route": "tickets"}, {"routes": {"tickets": Route("best", models)}})
        for models in (["groq/a"], ["gemini/b"])
    )
    assert before.exact_hash != after.exact_hash  # an admin has changed the route
    assert fastest == spaced != question()


def test_only_the_last_message_is_left_out_of_the_context():
    one, two = question(), question(messages=[SYSTEM, user("Refund it")])
    assert one.exact_hash != two.exact_hash and one.context_hash == two.context_hash


@pytest.mark.parametrize(
    "fields",
    [
        {"temperature": 1.5},
        {"messages": [user("cancel " + "x" * embed.SHORT_CHARS)]},
        {"messages": [user(ASK), {"role": "assistant", "content": "Which one?"}]},
        {"messages": [user("Hello!")]},  # no word in it says what it is about
    ],
)
def test_these_share_an_answer_only_with_an_identical_request(fields):
    found = question(**fields)
    assert found.exact_hash and not found.text and not found.context_hash


# ---------------------------------------------------------------- which words matter


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("How do I cancel the order?", "how can I cancel order"),
        ("How do I cancel my order?", "Hi, I want to cancel my order!"),
        ("What is your refund policy?", "Can you please tell me your refund policy?"),
        ("What is the capital of France?", "Tell me the capital of France."),
        ("What's the status of TMT-104233?", "Please show me the status of tmt-104233"),
        ("How long does a refund take?", "How much time does a refund take?"),
        ("Which restaurants are open now?", "What restaurants are open right now?"),
        ("Who\u2019s there?", "Who's there?"),
    ],
)
def test_other_words_for_the_same_question(one, two):
    assert cache.signature(one) == cache.signature(two) != ""


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("Refund order 1234", "Refund order 1243"),
        ("Refund order १२३४", "Refund order १२४३"),
        ("I paid ₹500", "I paid ₹5,000"),
        ("Is 1.5 enough?", "Is 15 enough?"),
        ("What is 5 + 3?", "What is 5 - 3?"),
        ("Refund two pizzas", "Refund three pizzas"),
        ("Refund 3 pizzas and 2 cokes", "Refund 3 cokes and 2 pizzas"),
        ("Open on 12/05/2026?", "Open on 05/12/2026?"),
        ("Open on Sunday?", "Open on Monday?"),
        ("Can I cancel it?", "Can I not cancel it?"),
        ("I have received my refund", "I haven't received my refund"),
        ("Cancel my order", "Confirm my order"),
        ("Show veg places", "Show non-veg places"),
        ("My first order", "My last order"),
        ("Order for Rahul", "Order for Priya"),
        ("Does the rider pay the customer?", "Does the customer pay the rider?"),
        ("Can I call you?", "Can you call me?"),
        ("Paid to the rider?", "Paid by the rider?"),
        ("मेरा ऑर्डर कहाँ है?", "मेरा रिफंड कहाँ है?"),
        ("👍", "👎"),
        ("Correct this: he do it", "Correct this: he does it"),
        ("Translate I am happy", "Translate we are happy"),
        ('What does "to be" mean?', 'What does "to do" mean?'),
        ("Explain\nthe a", "Explain\nthe an"),
        # A review found these. Up to then short words did not count.
        ("Is .5 kg enough?", "Is 5 kg enough?"),
        ("Balance is (500)", "Balance is 500"),
        ("What is 5!?", "What is 5?"),
        ("Mujhe do pizza chahiye", "Mujhe pizza chahiye"),  # "do" is two
        ("Dinner at 12 am?", "Dinner at 12?"),
        ("Transfer 500 to Rahul for Priya", "Transfer 500 for Rahul to Priya"),
        ("Did you pay for Rahul?", "Did you pay Rahul?"),
        ("Food for Rahul?", "Food with Rahul?"),
        ("Which is right, a hour or an hour?", "Which is right, an hour or a hour?"),
        ("Fix the grammar in he are here", "Fix the grammar in he is here"),
        ("Proofread I go to the school", "Proofread I go to school"),
        ("Do you ship to US?", "Do you ship to us?"),
        ("Is vitamin A safe?", "Is vitamin safe?"),
        ("What is the price of Apple?", "What is the price of an apple?"),
        ("Is my refund cancelled?", "Can my refund be cancelled?"),
        ("Tell me a joke", "What is a joke?"),
        ("Give me a refund", "What is a refund?"),
        ("How do I pay you?", "How do you pay me?"),
    ],
)
def test_one_word_that_matters_is_enough(one, two):
    assert cache.signature(one) != cache.signature(two)


def test_the_words_of_a_huge_message_are_never_counted(monkeypatch):
    """It would hold up all other requests of this worker for a second."""
    monkeypatch.setattr(cache, "signature", None)  # calling it would fail
    assert question(messages=[user("cancel " * 300_000)]).exact_hash


# ---------------------------------------------------------------- which answers are kept


def answer(content="Sure.", finish="stop", **message) -> ChatResponse:
    choice = {"message": {"content": content, **message}, "finish_reason": finish}
    return ChatResponse(id="x", model="m", choices=[choice])


def test_only_a_clean_answer_is_kept():
    assert cache.is_clean(answer())
    call = {"id": "1", "function": {"name": "get_order"}}
    two = answer()
    two.choices *= 2
    for bad in (
        answer(finish="length"),
        answer(finish="content_filter"),
        answer(finish=None),
        answer(finish="tool_calls"),
        answer(tool_calls=[call]),
        answer(content=None),
        answer(content=" \n"),
        answer(content="Call Asha on 98765 43210."),
        two,
    ):
        assert not cache.is_clean(bad)
