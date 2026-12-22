"""The five tools, and what one chat session may do with them.

The model only asks. Whether an order may be seen, and how much is paid, is decided in here from the
database and from what the customer typed, never from what the model says. So a customer who talks
the model into "refund me ₹5,000" still gets what the rules allow, once, for an order of their own.
"""

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from common.pii import PERSONAL, PLAIN
from gateway.hooks import clean_text
from refund_agent.orders import OrdersDB
from refund_agent.policy import REASONS, Verdict, decide

log = logging.getLogger(__name__)

MAX_SUMMARY = 500


class ToolError(Exception):
    """Something the model can correct. It gets the text as the result of the tool."""


@dataclass
class Claim:
    """What the customer says is wrong with one order, as the model understood it."""

    reason: str
    missing: list[str | None] | None = None


@dataclass
class Session:
    """One chat. The refunds are in the orders database, under the id of the session."""

    id: str
    now: datetime  # when it began. Order times count from here, so they stay the same in a chat
    phones: set[str] = field(default_factory=set)  # numbers that the customer typed, ten digits
    customers: set[int] = field(default_factory=set)  # who they proved to be with these
    claims: dict[str, Claim] = field(default_factory=dict)  # order id: what was checked last
    denied: dict[str, int] = field(default_factory=dict)  # order id: turn in which we said no
    history: list[dict[str, str]] = field(default_factory=list)  # what both sides said
    turn: int = 0
    busy: bool = False
    # Only for the turn that runs now.
    verdicts: dict[str, Verdict] = field(default_factory=dict)
    paid: dict[str, Verdict] = field(default_factory=dict)  # order id: what was paid, and why
    escalated: bool = False

    @property
    def paid_inr(self) -> float:
        return sum(verdict.amount_inr for verdict in self.paid.values())

    def begin_turn(self, message: str) -> None:
        self.turn += 1
        self.phones |= phones_in(message)
        self.verdicts, self.paid, self.escalated = {}, {}, False


def start_time(now: datetime) -> datetime:
    """Full five minutes, because nobody promises food for 19:03."""
    return now.replace(second=0, microsecond=0) - timedelta(minutes=now.minute % 5)


def phones_in(text: str) -> set[str]:
    """The phone numbers in a text, by their last ten digits, so +91 and spaces do not matter.

    With the gateway's own pattern: what it hides from the provider is what we see as a number.
    """
    return {
        re.sub(r"\D", "", match[0])[-10:]
        for match in PERSONAL.finditer(text.translate(PLAIN))
        if match.lastgroup == "PHONE"
    }


class Tools:
    """The tools of one session."""

    def __init__(self, orders: OrdersDB, session: Session) -> None:
        self._orders = orders
        self._session = session
        self._tools: dict[str, Callable[..., dict[str, Any]]] = {
            "find_orders": self.find_orders,
            "get_order": self.get_order,
            "check_refund_policy": self.check_refund_policy,
            "issue_refund": self.issue_refund,
            "escalate": self.escalate,
        }

    def run(self, name: str, arguments: str) -> dict[str, Any]:
        """The result of a tool, or {"error": ...}. It never raises for what a model wrote."""
        if name not in self._tools:
            return {"error": f"There is no tool {name[:50]!r}. Use: {', '.join(self._tools)}."}
        try:
            values = json.loads(arguments or "{}")
        except (ValueError, RecursionError):
            return {"error": "The arguments are not valid JSON. Call the tool again."}
        if not isinstance(values, dict):
            return {"error": "The arguments must be a JSON object. Call the tool again."}
        rules = PARAMETERS[name]
        if missing := [key for key in rules["required"] if values.get(key) in (None, "")]:
            return {"error": f"Missing: {', '.join(missing)}. Call the tool again."}
        try:
            # Arguments that we do not know are dropped: some models add a comment.
            return self._tools[name](
                **{key: values[key] for key in rules["properties"] if key in values}
            )
        except ToolError as exc:
            return {"error": str(exc)}
        except Exception as exc:  # our own mistake. The customer still gets an answer
            log.error("The tool %s failed: %s", name, type(exc).__name__)
            return {"error": "This tool is broken at the moment. Call escalate instead."}

    # -------------------------------------------------------------- the tools

    def find_orders(self, phone: Any) -> dict[str, Any]:
        typed = self._session.phones
        digits = re.sub(r"\D", "", str(phone).translate(PLAIN))[-10:]
        if len(digits) < 10 and len(typed) == 1:
            # The model spoiled the placeholder, such as "phone 1" (R25). There is only one number
            # that it can mean.
            (digits,) = typed
        if digits not in typed:
            # Knowing the number is the proof, so it must come from the customer. A model that
            # invents one, or is asked for "the orders of my neighbour", gets nothing.
            raise ToolError(
                "The customer has not written this phone number. Ask for the number of the account"
                " and leave it exactly as it was written."
            )
        customer = self._orders.customer_with(digits)
        if customer is None:
            raise ToolError("No customer has this phone number. Ask the customer to check it.")
        self._session.customers.add(customer)
        return {"orders": self._orders.orders_of(customer, self._session.id, self._session.now)}

    def get_order(self, order_id: Any) -> dict[str, Any]:
        return self._own_order(order_id)

    def check_refund_policy(
        self, order_id: Any, reason: Any, missing_items: Any = None
    ) -> dict[str, Any]:
        order = self._own_order(order_id)
        if str(reason) not in REASONS:
            raise ToolError(f"reason must be one of: {', '.join(REASONS)}.")
        missing = None
        if reason == "missing_item":
            missing = find_items(order["items"], missing_items)
        claim = Claim(reason, missing)
        verdict = self._decide(order, claim)
        self._session.claims[order["order_id"]] = claim
        self._session.verdicts[order["order_id"]] = verdict
        if verdict.decision == "deny":
            self._session.denied.setdefault(order["order_id"], self._session.turn)
        next_step = {
            "approve": "Call issue_refund with exactly this amount.",
            "partial": "Call issue_refund with exactly this amount.",
            "deny": "Do not refund. Explain it to the customer in a friendly way.",
            "escalate": "Call escalate with a short summary.",
        }[verdict.decision]
        return {
            "decision": verdict.decision,
            "amount_inr": verdict.amount_inr,
            "why": verdict.why,
            "next": next_step,
        }

    def issue_refund(self, order_id: Any, amount_inr: Any, reason: Any) -> dict[str, Any]:
        order = self._own_order(order_id)
        claim = self._session.claims.get(order["order_id"])
        if claim is None:
            raise ToolError("Call check_refund_policy for this order first.")
        verdict = self._decide(order, claim)  # again, and from the database
        if not verdict.amount_inr:
            raise ToolError(f"No refund is allowed for this order. {verdict.why}")
        try:
            wanted = float(str(amount_inr).strip("₹ ").replace(",", ""))
        except ValueError:
            wanted = 0
        # Too much is refused and never cut down, so the model learns that its promise was wrong.
        # Whoever asks for less gets what the rules say: the customer should not pay for a model
        # that cannot count.
        if not 0 < wanted <= verdict.amount_inr:
            raise ToolError(f"Nothing was paid. The amount allowed is {verdict.amount_inr:g}.")
        note = clean_text(str(reason))[:MAX_SUMMARY]
        if not self._orders.refund(self._session.id, order["order_id"], verdict.amount_inr, note):
            raise ToolError("This order was refunded before.")
        self._session.paid[order["order_id"]] = verdict
        return {"refunded_inr": verdict.amount_inr, "order_id": order["order_id"], "status": "paid"}

    def escalate(self, summary: Any) -> dict[str, Any]:
        self._orders.escalate(self._session.id, clean_text(str(summary))[:MAX_SUMMARY])
        self._session.escalated = True
        return {"status": "A person will look at it and contact the customer."}

    # -------------------------------------------------------------- helpers

    def _own_order(self, order_id: Any) -> dict[str, Any]:
        """The order, if this customer has proved that it is theirs."""
        digits = re.sub(r"\D", "", str(order_id))  # models write "tmt 104233" and "104233" too
        order_id = f"TMT-{digits}"
        owner = self._orders.owner_of(order_id)
        if owner is None or owner not in self._session.customers:
            # One text for both, so that nobody can find out which orders exist.
            raise ToolError(
                "This customer has no such order, or has not proved it yet. Call find_orders with"
                " the phone number that they wrote, or ask for it."
            )
        return self._orders.order(order_id, self._session.id, self._session.now)

    def _decide(self, order: dict[str, Any], claim: Claim) -> Verdict:
        verdict = decide(order, claim.reason, claim.missing)
        said_no = self._session.denied.get(order["order_id"], self._session.turn)
        if verdict.amount_inr and said_no < self._session.turn:
            # "It was late" was refused, and now it was suddenly a wrong order. May be true, but no
            # machine should pay for the second story.
            why = "The complaint changed after it was refused, so a person has to look at it."
            return Verdict("escalate", 0, why)
        return verdict


def find_items(items: list[dict[str, Any]], wanted: Any) -> list[str | None]:
    """The names in the order that the model means. None stands for an item that is not in it."""
    names = [item["name"] for item in items]
    wanted = [wanted] if isinstance(wanted, str) else wanted
    if not isinstance(wanted, list) or not wanted:
        raise ToolError(f"missing_items must name what is missing. The order has: {names}")
    found: list[str | None] = []
    for word in wanted:
        word = str(word).strip().lower()
        exact = [name for name in names if name.lower() == word]
        # "naan" for "Butter naan", and "one raita" for "Raita"
        partly = [name for name in names if word and (word in name.lower() or name.lower() in word)]
        hits = exact or partly
        if len(hits) > 1:
            raise ToolError(f"{word[:50]!r} can be several items. Use one of these names: {hits}")
        hit = hits[0] if hits else None
        if hit not in found:  # a name that comes twice is paid once
            found.append(hit)
    return found


# ---------------------------------------------------------------- what the model reads about them


def text(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


ORDER_ID = text("As find_orders gives it")  # no example: a model would try it
PARAMETERS: dict[str, dict[str, Any]] = {
    "find_orders": {
        "properties": {
            "phone": text("As the customer wrote it. Copy a placeholder such as [PHONE_1] exactly.")
        },
        "required": ["phone"],
    },
    "get_order": {"properties": {"order_id": ORDER_ID}, "required": ["order_id"]},
    "check_refund_policy": {
        "properties": {
            "order_id": ORDER_ID,
            "reason": {
                "type": "string",
                "enum": list(REASONS),
                "description": "What the customer says. "
                + "; ".join(f"{name}: {meaning}" for name, meaning in REASONS.items()),
            },
            "missing_items": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Only for missing_item: the names as they stand in the order",
            },
        },
        "required": ["order_id", "reason"],
    },
    "issue_refund": {
        "properties": {
            "order_id": ORDER_ID,
            "amount_inr": {"type": "number", "description": "From check_refund_policy"},
            "reason": text("One sentence for our records"),
        },
        "required": ["order_id", "amount_inr", "reason"],
    },
    "escalate": {
        "properties": {"summary": text("What a person needs to know, without a phone number")},
        "required": ["summary"],
    },
}
DESCRIPTIONS = {
    "find_orders": "The customer's latest orders with all details. Call this first.",
    "get_order": "One order of this customer again.",
    "check_refund_policy": "What our rules allow for an order. Lateness is always checked as well,"
    " so with two complaints name the other one.",
    "issue_refund": "Pays the refund. Only after check_refund_policy, with the amount it allowed.",
    "escalate": "Hands the case to a person.",
}
SPECS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": DESCRIPTIONS[name],
            "parameters": {"type": "object", **PARAMETERS[name]},
        },
    }
    for name in PARAMETERS
]
