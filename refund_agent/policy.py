"""The refund rules. They live here and nowhere else, and no model can change them.

They say the same as the prompt `refund-agent` and its dataset in eval_runner/refunds.py. A test
sends every case of the dataset through them.
"""

from dataclasses import dataclass
from typing import Any

LATE_AFTER_MIN = 30
MOST_INR = 2000  # a larger refund needs a person

REASONS = {
    "late": "it came too late",
    "missing_item": "something is missing",
    "wrong_order": "the customer got somebody else's food",
    "other": "a clear wish that fits none of these, such as a change of mind",
    "unclear": "we cannot tell what is wrong, or the order contradicts the customer",
}


@dataclass(frozen=True)
class Verdict:
    decision: str  # approve (all of it), partial, deny or escalate
    amount_inr: float
    why: str


def decide(order: dict[str, Any], reason: str, missing: list[str] | None = None) -> Verdict:
    """What the rules allow for this order. The first rule that fits decides.

    `missing` holds names of items as they stand in the order; None in it is one that the order
    does not have.
    """
    total = order["total_inr"]
    if order["refunded_before_inr"]:
        return Verdict("deny", 0, "This order was refunded before.")
    if reason == "unclear":
        return Verdict("escalate", 0, "The complaint is not clear, so a person has to look at it.")
    if reason == "missing_item" and None in (missing or [None]):
        return Verdict("escalate", 0, "The missing item is not in the order: they do not agree.")

    # Several can be true. The larger amount counts, never the sum.
    allowed = [(0.0, "None of the rules for a refund fits.")]
    if order["minutes_late"] > LATE_AFTER_MIN:  # a fact that we know, whatever the customer says
        allowed.append(
            (total / 2, f"It came {order['minutes_late']} minutes late, so we refund half.")
        )
    elif reason == "late":
        why = f"It came {order['minutes_late']} minutes late. We refund above {LATE_AFTER_MIN}."
        allowed = [(0.0, why)]
    if reason == "missing_item":
        price = sum(item["price_inr"] for item in order["items"] if item["name"] in missing)
        allowed.append((price, f"The price of what is missing: {', '.join(missing)}."))
    if reason == "wrong_order":
        allowed.append((total, "A wrong order is refunded completely."))
    amount, why = max(allowed, key=lambda option: option[0])

    if amount > MOST_INR:
        return Verdict("escalate", 0, f"The refund would be above ₹{MOST_INR}: a person decides.")
    if not amount:
        return Verdict("deny", 0, why)
    return Verdict("approve" if amount == total else "partial", amount, why)
