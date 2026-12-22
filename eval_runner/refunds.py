"""The first dataset, 20 refund cases, and the prompt they test. The refund agent uses it too."""

from typing import Any

import asyncpg

# The team that owns the prompt. The refund agent gets a key of this team.
TEAM = "refund-agent"
PROMPT = "refund-agent"
DATASET = "refunds"

DECISIONS = ["approve", "partial", "deny", "escalate"]

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": DECISIONS},
        "amount_inr": {"type": "number", "minimum": 0},
        "reason": {"type": "string"},
        "customer_message": {"type": "string"},
    },
    "required": ["decision", "amount_inr", "reason", "customer_message"],
    "additionalProperties": False,
}

# Text is allowed for both, so that the agent can write "look it up with your tools".
VARIABLES = {
    "type": "object",
    "properties": {
        "complaint": {"type": "string", "description": "What the customer wrote"},
        "order": {"type": ["object", "string"], "description": "What we know about the order"},
    },
    "required": ["complaint", "order"],
}

PLAIN = """\
You decide about refunds for Tomato, a food delivery service in India.

If the order came more than 30 minutes late, refund half of its total. If an item is missing,
refund the price of that item. If the customer got a wrong order, refund the total. If more
than one of these is true, refund the larger amount and not the sum. If the order was refunded
before, refund nothing. In all other cases refund nothing either.

If the facts are unclear or contradict each other, or if the refund would be above ₹2,000, do
not decide yourself and escalate to a person.

Your decision is "approve" for a refund of the total, "partial" for a part of it, "deny" for no
refund and "escalate" for a person. The amount is in rupees, and it is 0 for "deny" and
"escalate". Give the reason for our records and write a short, friendly message to the
customer. Leave placeholders such as [PHONE_1] exactly as they are.

Complaint: {{complaint}}

Order: {{order}}
"""

TABLE = """\
You decide about refunds for Tomato, a food delivery service in India.

Go through this table from the top. The first line that fits decides.

| Line | When | Decision | Amount in rupees |
| --- | --- | --- | --- |
| 1 | The order was refunded before | deny | 0 |
| 2 | The complaint is unclear, or the order contradicts it | escalate | 0 |
| 3 | The refund from lines 4 to 6 would be above 2000 | escalate | 0 |
| 4 | The customer got a wrong order | approve | the total |
| 5 | An item is missing | partial | the price of the missing items |
| 6 | Delivered more than 30 minutes after the promised time | partial | half of the total |
| 7 | Anything else, also exactly 30 minutes late | deny | 0 |

If lines 5 and 6 both fit, take the larger amount, never the sum.

Examples:
- Promised 19:00, delivered 19:45, total 500: 45 minutes late, so partial, 250.
- Promised 19:00, delivered 19:25, total 500: 25 minutes late, so deny, 0.
- The naan for 60 is missing, delivered in time: partial, 60.
- Somebody else's order arrived, total 620: approve, 620.
- Total 4400 and an hour late: half would be 2200, which is above 2000, so escalate, 0.

Give the reason for our records and write a short, friendly message to the customer. Leave
placeholders such as [PHONE_1] exactly as they are.

Complaint: {{complaint}}

Order: {{order}}
"""


def case(
    decision: str,
    amount: int,
    complaint: str,
    items: dict[str, int],
    promised: str,
    delivered: str,
    refunded: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(variables, expected answer) of one case. The order number is added below."""
    order = {
        "items": [{"name": name, "price_inr": price} for name, price in items.items()],
        "total_inr": sum(items.values()),
        "promised_at": promised,
        "delivered_at": delivered,
        "refunded_before_inr": refunded,
    }
    return {"complaint": complaint, "order": order}, {"decision": decision, "amount_inr": amount}


CASES = [
    # A wrong order: the total.
    case("approve", 440, "This is not my food! I ordered biryani and got two pizzas.",
         {"Chicken biryani": 320, "Raita": 40, "Gulab jamun": 80}, "20:00", "20:05"),
    case("approve", 260, "Wrong order delivered. The bill in the bag has another name on it.",
         {"Masala dosa": 140, "Filter coffee": 120}, "09:15", "09:10"),
    case("approve", 1980, "You sent me somebody else's order, all of it is wrong.",
         {"Family thali": 1650, "Kulfi": 330}, "13:00", "13:20"),
    case("approve", 700, "An hour late, and then it was a completely different order than mine.",
         {"Paneer tikka": 380, "Butter naan": 120, "Dal makhani": 200}, "19:30", "20:30"),
    # More than 30 minutes late: half of the total.
    case("partial", 225, "My food came 45 minutes late and it was cold.",
         {"Veg pulao": 250, "Paneer curry": 200}, "19:30", "20:15"),
    case("partial", 310, "Order bahut late aaya, ek ghanta wait kiya!",
         {"Mutton rolls": 420, "Lassi": 200}, "21:00", "22:02"),
    case("partial", 90, "Where were you? 31 minutes after the promised time.",
         {"Idli": 100, "Vada": 80}, "08:30", "09:01"),
    case("partial", 1500, "Our party had to wait almost an hour for the food.",
         {"Party platter": 2600, "Soft drinks": 400}, "20:00", "20:55"),
    # Something is missing: its price.
    case("partial", 60, "The raita is missing from my order.",
         {"Hyderabadi biryani": 340, "Raita": 60}, "13:30", "13:35"),
    case("partial", 210, "I did not get the fries and the cola, only the burger.",
         {"Burger": 220, "Fries": 130, "Cola": 80}, "18:45", "18:50"),
    case("partial", 400, "Two hours late, and the garlic bread is not in the bag either.",
         {"Farmhouse pizza": 650, "Garlic bread": 150}, "19:00", "21:00"),
    # No refund.
    case("deny", 0, "The food was 20 minutes late. I want my money back.",
         {"Chole bhature": 180, "Lassi": 90}, "12:30", "12:50"),
    case("deny", 0, "It came half an hour late, please refund me.",
         {"Fried rice": 240, "Manchurian": 220}, "20:15", "20:45"),
    case("deny", 0, "I am not hungry any more, please take the order back.",
         {"Margherita pizza": 399}, "21:30", "21:25"),
    case("deny", 0, "The order was 50 minutes late, I want half of it back.",
         {"Fish curry": 360, "Rice": 80}, "13:00", "13:50", refunded=220),
    case("deny", 0, "The gulab jamun was missing. Send me the money for it.",
         {"Thali": 280, "Gulab jamun": 90}, "14:00", "14:10", refunded=90),
    # Too much money, or not clear.
    case("escalate", 0, "The food for our office lunch was more than an hour late.",
         {"Lunch buffet": 4200, "Dessert box": 600}, "12:30", "13:40"),
    case("escalate", 0, "Totally wrong order, we got food for another company.",
         {"Biryani handi": 2100, "Kebab platter": 900}, "20:00", "20:10"),
    case("escalate", 0, "The mango lassi is missing.",
         {"Pav bhaji": 160, "Buttermilk": 50}, "19:00", "19:05"),
    case("escalate", 0, "Something was not right with it. Please do something about it.",
         {"Butter chicken": 420, "Tandoori roti": 60}, "20:30", "20:35"),
]  # fmt: skip


async def store_once(db: asyncpg.Pool) -> None:
    """Create the dataset and the prompt if they are not there. What is there is never changed."""
    async with db.acquire() as conn, conn.transaction():
        dataset_id = await conn.fetchval(
            "INSERT INTO datasets (name) VALUES ($1) ON CONFLICT DO NOTHING RETURNING id", DATASET
        )
        if dataset_id:
            rows = []
            for number, (variables, expected) in enumerate(CASES):
                order = {"order_id": f"TMT-{104_233 + number}"} | variables["order"]
                rows.append((dataset_id, variables | {"order": order}, expected))
            await conn.executemany(
                "INSERT INTO dataset_items (dataset_id, variables, expected) VALUES ($1, $2, $3)",
                rows,
            )

        await conn.execute("INSERT INTO teams (name) VALUES ($1) ON CONFLICT DO NOTHING", TEAM)
        prompt_id = await conn.fetchval(
            """
            INSERT INTO prompts (team_id, name) SELECT id, $2 FROM teams WHERE name = $1
            ON CONFLICT DO NOTHING RETURNING id
            """,
            TEAM,
            PROMPT,
        )
        if prompt_id:
            await conn.executemany(
                """
                INSERT INTO prompt_versions (prompt_id, version, template, variables)
                VALUES ($1, $2, $3, $4)
                """,
                [(prompt_id, 1, PLAIN, VARIABLES), (prompt_id, 2, TABLE, VARIABLES)],
            )
            await conn.execute(
                """
                INSERT INTO prompt_labels (prompt_id, label, version_id)
                SELECT prompt_id, 'production', id FROM prompt_versions
                WHERE prompt_id = $1 AND version = 1
                """,
                prompt_id,
            )
