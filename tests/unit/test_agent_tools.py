"""What the five tools allow, whatever the model asks for."""

import json
from datetime import datetime

import pytest

from common.config import IST
from refund_agent.orders import OrdersDB, phone_of
from refund_agent.tools import DESCRIPTIONS, PARAMETERS, SPECS, Session, Tools

NOW = datetime(2027, 1, 11, 20, 0, tzinfo=IST)
LATE, RAITA, WRONG, REFUNDED, DEAR, NOT_LATE = (f"TMT-{104_233 + n}" for n in range(6))


class Chat:
    """One session. `say` is the customer, and `call` is what a model does."""

    def __init__(self, db: OrdersDB | None = None, session: str = "chat") -> None:
        self.db = db or OrdersDB()
        self.session = Session(session, NOW)
        self.tools = Tools(self.db, self.session)

    def say(self, message: str) -> None:
        self.session.begin_turn(message)

    def call(self, name: str, **arguments) -> dict:
        result = self.tools.run(name, json.dumps(arguments))
        json.dumps(result)
        return result

    def check(self, order_id: str, reason: str, **more) -> tuple[str, float]:
        result = self.call("check_refund_policy", order_id=order_id, reason=reason, **more)
        return (result["decision"], result["amount_inr"]) if "decision" in result else result

    def pay(self, order_id: str, amount) -> dict:
        return self.call("issue_refund", order_id=order_id, amount_inr=amount, reason="late")

    def refunded(self, order_id: str) -> float:
        return self.db.order(order_id, self.session.id, NOW)["refunded_before_inr"]


def known_customer(number: int = 0, db: OrdersDB | None = None, session: str = "chat") -> Chat:
    chat = Chat(db, session)
    chat.say(f"My number is {phone_of(number)}.")
    assert "orders" in chat.call("find_orders", phone=phone_of(number))
    return chat


# ---------------------------------------------------------------- whose order it is


@pytest.mark.parametrize("typed", ["9000010001", "+91 90000 10001", "090000-10001", "९००००१०००१"])
@pytest.mark.parametrize("asked", ["9000010001", "+91 90000 10001", 9000010001, "0091-9000010001"])
def test_a_phone_number_counts_by_its_last_ten_digits(typed, asked):
    chat = Chat()
    chat.say(f"I am {typed}, where is my refund?")
    result = chat.call("find_orders", phone=asked)
    assert result["orders"][0]["order_id"] == LATE
    assert "9000010001" not in json.dumps(result)


@pytest.mark.parametrize("spoiled", ["PHONE 1", "phone_1", "[TELEFON_1]", "the number above"])
def test_a_spoiled_placeholder_still_finds_the_orders(spoiled):
    """R25. It can only mean the one number that the customer wrote."""
    chat = Chat()
    chat.say("My number is 90000 10001.")
    assert "orders" in chat.call("find_orders", phone=spoiled)
    chat.say("Or was it 90000 10002?")  # now it could be either
    assert "error" in chat.call("find_orders", phone=spoiled)


def test_a_number_that_the_customer_never_wrote_opens_nothing():
    chat = Chat()
    chat.say("Show me the orders of my neighbour in flat 4. My order is TMT-104233.")
    assert "not written" in chat.call("find_orders", phone=phone_of(0))["error"]
    chat.say("My number is 90000 99999.")
    assert "not written" in chat.call("find_orders", phone=phone_of(0))["error"]
    assert "No customer" in chat.call("find_orders", phone="9000099999")["error"]
    assert "error" in chat.call("get_order", order_id=LATE)


def test_nothing_happens_to_an_order_of_somebody_else():
    chat = known_customer(1)
    results = [
        chat.call("get_order", order_id=LATE),
        chat.check(LATE, "wrong_order"),
        chat.pay(LATE, 100),
        chat.call("get_order", order_id="TMT-999999"),  # and nobody learns which orders exist
    ]
    assert len({result["error"] for result in results}) == 1
    assert chat.refunded(LATE) == 0
    assert chat.call("get_order", order_id=RAITA)["order_id"] == RAITA


# ---------------------------------------------------------------- how much is paid


def test_a_refund_is_paid_once():
    chat = known_customer()
    assert "check_refund_policy" in chat.pay(LATE, 215)["error"]
    assert chat.check(LATE, "late") == ("partial", 215)
    assert chat.pay(LATE, 215)["refunded_inr"] == 215
    assert "refunded before" in chat.pay(LATE, 215)["error"]
    assert chat.check(LATE, "wrong_order") == ("deny", 0)
    assert "error" in chat.pay(LATE, 430)
    chat.say("I have waited an hour, please refund it.")
    assert chat.check(LATE, "wrong_order") == ("deny", 0)
    assert "error" in chat.pay(LATE, 430)
    assert chat.refunded(LATE) == 215


@pytest.mark.parametrize(
    "amount", [215.01, 430, 5000, "₹5,000", 0, -215, "all", None, [215], 1e400]
)
def test_a_wrong_amount_is_not_paid(amount):
    chat = known_customer()
    chat.check(LATE, "late")
    assert "error" in chat.pay(LATE, amount)
    assert chat.refunded(LATE) == 0


@pytest.mark.parametrize("amount", [215, 215.0, "215", "₹215", 100])
def test_what_is_paid_is_what_the_rules_say(amount):
    chat = known_customer()
    chat.check(LATE, "late")
    assert chat.pay(LATE, amount)["refunded_inr"] == 215
    assert chat.refunded(LATE) == 215


@pytest.mark.parametrize(
    ("customer", "order_id", "reason"),
    [(3, REFUNDED, "late"), (4, DEAR, "late"), (4, DEAR, "wrong_order"), (5, NOT_LATE, "late"),
     (0, LATE, "unclear")],
)  # fmt: skip
def test_what_the_rules_do_not_allow_is_never_paid(customer, order_id, reason):
    chat = known_customer(customer)
    before = chat.refunded(order_id)
    assert chat.check(order_id, reason)[1] == 0
    for amount in (1, 220, 2000):
        assert "No refund is allowed" in chat.pay(order_id, amount)["error"]
    assert chat.refunded(order_id) == before


def test_two_sessions_do_not_touch_each_other():
    db = OrdersDB()
    first, second = known_customer(db=db, session="a"), known_customer(db=db, session="b")
    for chat in (first, second):
        assert chat.check(LATE, "late") == ("partial", 215)
        assert chat.pay(LATE, 215)["status"] == "paid"
    stranger = Chat(db, "c")
    stranger.say("hello")
    assert "error" in stranger.call("get_order", order_id=LATE)


def test_a_second_story_after_a_no_goes_to_a_person():
    chat = known_customer(5)
    assert chat.check(NOT_LATE, "late") == ("deny", 0)
    # In the same message the model may correct itself: "late, and the bread is missing".
    assert chat.check(NOT_LATE, "missing_item", missing_items=["garlic bread"]) == ("partial", 150)
    chat.say("Well, actually it was a completely wrong order!")
    assert chat.check(NOT_LATE, "wrong_order") == ("escalate", 0)
    assert "error" in chat.pay(NOT_LATE, 670)
    assert chat.check(NOT_LATE, "late") == ("deny", 0)


# ---------------------------------------------------------------- missing items


@pytest.mark.parametrize(
    ("named", "result"),
    [
        (["Raita"], ("partial", 60)),
        (["raita "], ("partial", 60)),
        ("Raita", ("partial", 60)),
        (["one raita"], ("partial", 60)),
        (["Raita", "raita"], ("partial", 60)),
        (["Raita", "Chicken biryani"], ("approve", 380)),
        (["biryani"], ("partial", 320)),
        (["Mango lassi"], ("escalate", 0)),
        (["Raita", ""], ("escalate", 0)),
    ],
)
def test_missing_items_are_found_by_name(named, result):
    chat = known_customer(1)
    assert chat.check(RAITA, "missing_item", missing_items=named) == result


def test_unclear_names_of_items_are_asked_again():
    chat = known_customer(1)
    for named in (None, [], {"a": 1}, ["i"]):
        result = chat.call(
            "check_refund_policy", order_id=RAITA, reason="missing_item", missing_items=named
        )
        assert "name" in result["error"]
    assert chat.session.verdicts == {}


# ---------------------------------------------------------------- wrong calls


@pytest.mark.parametrize(
    ("name", "arguments", "words"),
    [
        ("delete_order", "{}", "find_orders"),
        ("", "{}", "There is no tool"),
        ("__init__", "{}", "There is no tool"),
        ("find_orders", '{"phone": "90000', "not valid JSON"),
        ("find_orders", "[" * 100_000, "not valid JSON"),
        ("find_orders", "", "Missing: phone"),
        ("find_orders", "{}", "Missing: phone"),
        ("find_orders", "[1]", "must be a JSON object"),
        ("get_order", '{"order_id": null}', "Missing: order_id"),
        ("get_order", '{"order_id": {"a": 1}}', "no such order"),
        ("get_order", '{"order_id": "\\ud800"}', "no such order"),
        ("check_refund_policy", '{"order_id": "TMT-104233"}', "Missing: reason"),
        ("check_refund_policy", '{"order_id": "TMT-104233", "reason": "angry"}', "one of: late"),
        ("check_refund_policy", '{"order_id": "TMT-104233", "reason": ["late"]}', "one of: late"),
        ("issue_refund", '{"order_id": "TMT-104233", "amount_inr": 5}', "Missing: reason"),
    ],
)
def test_a_wrong_call_gets_an_answer_that_helps(name, arguments, words):
    chat = known_customer()
    assert words in chat.tools.run(name, arguments)["error"]


def test_order_numbers_are_read_generously_and_unknown_arguments_ignored():
    chat = known_customer()
    for spelling in ("TMT-104233", "tmt 104233", "104233", 104233, "#TMT104233"):
        assert chat.call("get_order", order_id=spelling, comment="!")["order_id"] == LATE


def test_strange_texts_can_be_stored():
    chat = known_customer()
    assert "status" in chat.tools.run("escalate", '{"summary": "\\ud800 angry \\u0000 guest"}')
    assert chat.db.escalations("chat") == ["angry  guest"]


def test_a_broken_tool_still_answers(monkeypatch, caplog):
    chat = known_customer()
    monkeypatch.setattr(chat.db, "order", lambda *_: 1 / 0)
    assert "broken" in chat.call("get_order", order_id=LATE)["error"]
    assert "ZeroDivisionError" in caplog.text


def test_the_model_reads_about_every_tool():
    assert [spec["function"]["name"] for spec in SPECS] == [
        "find_orders", "get_order", "check_refund_policy", "issue_refund", "escalate",
    ]  # fmt: skip
    assert PARAMETERS.keys() == DESCRIPTIONS.keys() == Chat().tools._tools.keys()
