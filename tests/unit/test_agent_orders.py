"""The invented orders and the refund rules."""

import json
from datetime import datetime, timedelta

import pytest

from common.config import IST
from common.pii import redact
from eval_runner.refunds import CASES
from refund_agent.main import EXAMPLES
from refund_agent.orders import CUSTOMERS, ORDERS, SHOWN, OrdersDB, phone_of
from refund_agent.policy import Verdict, decide
from refund_agent.tools import Session, Tools, phones_in, start_time

NOW = datetime(2027, 1, 11, 20, 0, tzinfo=IST)


def all_orders(db: OrdersDB, now: datetime = NOW) -> list[dict]:
    return [order for n in range(CUSTOMERS) for order in db.orders_of(n, "chat", now)]


def test_the_data_is_the_same_after_every_start():
    first, second = OrdersDB(), OrdersDB()
    assert all_orders(first) == all_orders(second)
    ids = [f"TMT-{104_233 + n}" for n in range(ORDERS)]
    assert all(first.owner_of(order_id) is not None for order_id in ids)
    assert first.owner_of("TMT-104433") is None
    for number in range(CUSTOMERS):
        orders = first.orders_of(number, "chat", NOW)
        assert 1 <= len(orders) <= SHOWN
        assert {first.owner_of(order["order_id"]) for order in orders} == {number}


def test_nothing_in_an_order_looks_like_personal_data():
    """Or the gateway would hide it and the model could not read it (R24)."""
    db = OrdersDB()
    for minutes in range(0, 24 * 60, 185):
        for order in all_orders(db, NOW + timedelta(minutes=minutes)):
            text = json.dumps(order, ensure_ascii=False)
            assert redact(text) == text


def test_every_phone_number_is_hidden_from_providers():
    for number in range(CUSTOMERS):
        phone = phone_of(number)
        for spelling in (phone, f"+91 {phone[:5]} {phone[5:]}", f"0{phone}"):
            assert redact(spelling) == "[PHONE_1]"
            assert phones_in(f"It is {spelling}.") == {phone}


@pytest.mark.parametrize("day", [datetime(2026, 12, 24, 23, 58), datetime(2027, 1, 11, 4, 1)])
def test_there_is_an_order_of_today_on_every_day(day):
    order = OrdersDB().order("TMT-104233", "chat", start_time(day))
    assert order["day"] == "today"
    assert order["minutes_late"] == 45
    promised, delivered = order["promised_at"], order["delivered_at"]
    assert promised.endswith(("0", "5")) and promised < delivered < f"{day:%H:%M}"


def test_a_refund_counts_in_its_own_session_only():
    db = OrdersDB()

    def refunded(session: str) -> float:
        return db.order("TMT-104233", session, NOW)["refunded_before_inr"]

    assert db.refund("one", "TMT-104233", 215, "late")
    assert (refunded("one"), refunded("two")) == (215, 0)
    assert not db.refund("one", "TMT-104233", 1, "again")
    assert db.refund("two", "TMT-104233", 215, "late")
    db.forget("one")
    assert (refunded("one"), refunded("two")) == (0, 215)


# ---------------------------------------------------------------- the rules


def reason_for(complaint: str) -> tuple[str, list[str | None] | None]:
    """How a good model understands the complaints of the dataset."""
    missing = {
        "The raita is missing": ["Raita"],
        "the fries and the cola": ["Fries", "Cola"],
        "garlic bread is not in the bag": ["Garlic bread"],
        "The gulab jamun was missing": ["Gulab jamun"],
        "The mango lassi is missing": [None],
    }
    for words, items in missing.items():
        if words in complaint:
            return "missing_item", items
    for words in ("not my food", "rong order", "somebody else", "different order"):
        if words in complaint:
            return "wrong_order", None
    if "Something was not right" in complaint:
        return "unclear", None
    return ("other" if "not hungry" in complaint else "late"), None


@pytest.mark.parametrize(("variables", "expected"), CASES)
def test_the_rules_agree_with_the_dataset(variables, expected):
    order = dict(variables["order"])
    clock = [datetime.strptime(order[name], "%H:%M") for name in ("promised_at", "delivered_at")]
    order["minutes_late"] = max(0, (clock[1] - clock[0]).total_seconds() // 60)
    verdict = decide(order, *reason_for(variables["complaint"]))
    assert {"decision": verdict.decision, "amount_inr": verdict.amount_inr} == expected


def order(total: int = 500, late: int = 0, refunded: int = 0) -> dict:
    items = [{"name": "Thali", "price_inr": total - 60}, {"name": "Raita", "price_inr": 60}]
    return {
        "items": items, "total_inr": total, "minutes_late": late, "refunded_before_inr": refunded
    }  # fmt: skip


@pytest.mark.parametrize(
    ("facts", "claim", "decision", "amount"),
    [
        ({"late": 30}, ("late",), "deny", 0),
        ({"late": 31}, ("late",), "partial", 250),
        ({"late": 31}, ("other",), "partial", 250),  # we know it, whatever the customer says
        ({"late": 31}, ("missing_item", ["Raita"]), "partial", 250),  # the larger, not the sum
        ({"late": 31}, ("missing_item", ["Thali"]), "partial", 440),
        ({}, ("missing_item", ["Thali", "Raita"]), "approve", 500),
        ({}, ("missing_item", ["Raita", None]), "escalate", 0),
        ({}, ("missing_item", None), "escalate", 0),
        ({"total": 2000}, ("wrong_order",), "approve", 2000),
        ({"total": 2001}, ("wrong_order",), "escalate", 0),
        ({"total": 4000, "late": 40}, ("late",), "partial", 2000),
        ({"total": 4001, "late": 40}, ("late",), "escalate", 0),
        ({"total": 4001, "late": 40}, ("missing_item", ["Raita"]), "escalate", 0),
        ({"total": 455, "late": 40}, ("late",), "partial", 227.5),
        ({"late": 40, "refunded": 1}, ("wrong_order",), "deny", 0),
        ({"refunded": 1}, ("unclear",), "deny", 0),
        ({"late": 40}, ("unclear",), "escalate", 0),
        ({}, ("other",), "deny", 0),
    ],
)
def test_the_edges_of_the_rules(facts, claim, decision, amount):
    verdict = decide(order(**facts), *claim)
    assert (verdict.decision, verdict.amount_inr) == (decision, amount)
    assert verdict.why


def test_every_example_on_the_page_shows_another_rule():
    db = OrdersDB()
    reasons = ["late", "missing_item", "wrong_order", "late", "late", "late", "unclear", "other"]
    decisions = []
    for example, reason in zip(EXAMPLES, reasons, strict=True):
        session = Session("chat", NOW)
        session.begin_turn(example["message"])
        tools = Tools(db, session)
        newest = tools.find_orders(*session.phones)["orders"][0]
        assert newest["day"] == "today"
        tools.check_refund_policy(newest["order_id"], reason, ["Raita"])
        (verdict,) = session.verdicts.values()
        assert isinstance(verdict, Verdict)
        decisions.append((verdict.decision, verdict.amount_inr))
    assert decisions == [
        ("partial", 215), ("partial", 60), ("approve", 290), ("deny", 0),
        ("escalate", 0), ("deny", 0), ("escalate", 0), ("deny", 0),
    ]  # fmt: skip
