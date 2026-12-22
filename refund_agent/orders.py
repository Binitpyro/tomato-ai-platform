"""The invented orders database: 50 customers and 200 orders in SQLite, in memory.

It is filled by code at every start, always with the same data. Times are stored as "minutes ago"
and counted from the start of a chat, so there is an order of today on every day of the year.

Refunds belong to one chat session. Hundreds of strangers use the same demo, and what one of them
gets back must not make the order "already refunded" for the next one.
"""

import random
import sqlite3
from datetime import datetime, timedelta
from typing import Any

FIRST_ORDER = 104_233  # not ten digits, so nobody takes an order number for a phone number (R24)
CUSTOMERS, ORDERS = 50, 200
SHOWN = 5  # how many orders of a customer the model gets: the latest ones
BEFORE = ""  # the "session" of a refund that happened before every chat

FIRST_NAMES = "Asha Rohan Meera Kabir Divya Arjun Nisha Farhan Priya Vikram".split()
LAST_NAMES = "Nair Iyer Khan Sharma Reddy".split()
PAYMENTS = ["UPI", "card", "cash on delivery", "wallet"]
MENU = {
    "Chicken biryani": 320, "Paneer tikka": 280, "Masala dosa": 140, "Butter chicken": 380,
    "Veg pulao": 220, "Chole bhature": 180, "Dal makhani": 240, "Fish curry": 360,
    "Butter naan": 60, "Raita": 60, "Gulab jamun": 80, "Mango lassi": 90, "Garlic bread": 150,
    "Kulfi": 110, "Filter coffee": 70, "Farmhouse pizza": 520,
}  # fmt: skip

# The first customers are for the examples on the page: (items, minutes late, refunded before).
# Their order is of today. All other orders are chosen by chance.
DEMO = [
    ({"Paneer tikka": 280, "Butter naan": 60, "Mango lassi": 90}, 45, 0),
    ({"Chicken biryani": 320, "Raita": 60}, 5, 0),
    ({"Masala dosa": 140, "Filter coffee": 70, "Gulab jamun": 80}, 10, 0),
    ({"Butter chicken": 380, "Butter naan": 60}, 50, 220),
    ({"Party platter": 4200, "Dessert box": 600}, 70, 0),
    ({"Farmhouse pizza": 520, "Garlic bread": 150}, 20, 0),
    ({"Fish curry": 360, "Veg pulao": 220}, 0, 0),
    ({"Chole bhature": 180, "Mango lassi": 90}, -5, 0),
]

TABLES = """
CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, phone TEXT UNIQUE, email TEXT);
CREATE TABLE orders (
    id TEXT PRIMARY KEY, customer_id INTEGER REFERENCES customers, payment TEXT,
    promised_minutes_ago INTEGER, minutes_late INTEGER);
CREATE INDEX orders_customer ON orders (customer_id);
CREATE TABLE items (order_id TEXT REFERENCES orders, name TEXT, price_inr INTEGER);
CREATE INDEX items_order ON items (order_id);
-- The key makes a second refund of the same order impossible, whatever the code above does.
CREATE TABLE refunds (
    session TEXT, order_id TEXT REFERENCES orders, amount_inr REAL, reason TEXT,
    PRIMARY KEY (session, order_id));
CREATE TABLE escalations (session TEXT, summary TEXT);
"""


class OrdersDB:
    """All calls are plain ones: they take microseconds, because everything is in memory."""

    def __init__(self) -> None:
        self._db = sqlite3.connect(":memory:")
        self._db.row_factory = sqlite3.Row
        self._db.executescript(TABLES)
        self._fill()

    def _fill(self) -> None:
        chance = random.Random(FIRST_ORDER)  # noqa: S311  a fixed seed: the same data every time
        for number in range(CUSTOMERS):
            name = f"{FIRST_NAMES[number % 10]} {LAST_NAMES[number // 10]}"
            email = f"{name.lower().replace(' ', '.')}@example.com"
            self._db.execute(
                "INSERT INTO customers VALUES (?, ?, ?, ?)", (number, name, phone_of(number), email)
            )
        for number in range(ORDERS):
            if number < len(DEMO):
                customer, minutes_ago = number, 180
                items, late, refunded = DEMO[number]
            else:
                # Everybody gets one of these, and who gets the rest is left to chance.
                turn = number - len(DEMO)
                customer = turn if turn < CUSTOMERS else chance.randrange(len(DEMO), CUSTOMERS)
                minutes_ago = chance.randrange(2, 60) * 24 * 60 + chance.randrange(-300, 300, 5)
                items = dict(chance.sample(sorted(MENU.items()), chance.randint(1, 4)))
                late, refunded = chance.choice([-10, -5, 0, 0, 5, 10, 15, 20, 30, 35, 55]), 0
                if customer < len(DEMO):
                    late = 0  # one problem for each example customer, or the model has to guess
                if late > 30 and chance.random() < 0.3:
                    refunded = sum(items.values()) / 2
            order_id = f"TMT-{FIRST_ORDER + number}"
            payment = chance.choice(PAYMENTS)
            self._db.execute(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?)",
                (order_id, customer, payment, minutes_ago, late),
            )
            rows = [(order_id, name, price) for name, price in items.items()]
            self._db.executemany("INSERT INTO items VALUES (?, ?, ?)", rows)
            if refunded:
                self.refund(BEFORE, order_id, refunded, "late")
        self._db.commit()

    def customer_with(self, phone: str) -> int | None:
        """The id of the customer with this number: ten digits, without the country code."""
        row = self._db.execute("SELECT id FROM customers WHERE phone = ?", (phone,)).fetchone()
        return row and row["id"]

    def orders_of(self, customer_id: int, session: str, now: datetime) -> list[dict[str, Any]]:
        """The latest orders of a customer, newest first."""
        rows = self._db.execute(
            "SELECT id FROM orders WHERE customer_id = ? ORDER BY promised_minutes_ago LIMIT ?",
            (customer_id, SHOWN),
        ).fetchall()
        return [self.order(row["id"], session, now) for row in rows]

    def owner_of(self, order_id: str) -> int | None:
        row = self._db.execute(
            "SELECT customer_id FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        return row and row["customer_id"]

    def order(self, order_id: str, session: str, now: datetime) -> dict[str, Any]:
        """One order, in the words of the eval dataset, because the prompt was tested with those."""
        row = self._db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        items = self._db.execute(
            "SELECT name, price_inr FROM items WHERE order_id = ?", (order_id,)
        ).fetchall()
        refunded = self._db.execute(
            "SELECT coalesce(sum(amount_inr), 0) FROM refunds"
            " WHERE order_id = ? AND session IN (?, ?)",
            (order_id, BEFORE, session),
        ).fetchone()[0]
        promised = now - timedelta(minutes=row["promised_minutes_ago"])
        delivered = promised + timedelta(minutes=row["minutes_late"])
        return {
            "order_id": order_id,
            "day": day_in_words(promised, now),
            "items": [dict(item) for item in items],
            "total_inr": sum(item["price_inr"] for item in items),
            "promised_at": f"{promised:%H:%M}",
            "delivered_at": f"{delivered:%H:%M}",
            # Worked out here, because models are bad at sums across midnight.
            "minutes_late": max(0, row["minutes_late"]),
            "paid_with": row["payment"],
            "refunded_before_inr": refunded,
        }

    def refund(self, session: str, order_id: str, amount_inr: float, reason: str) -> bool:
        """Pay, or return False when this session has a refund for the order already."""
        done = self._db.execute(
            "INSERT OR IGNORE INTO refunds VALUES (?, ?, ?, ?)",
            (session, order_id, amount_inr, reason),
        )
        return done.rowcount == 1

    def escalate(self, session: str, summary: str) -> None:
        self._db.execute("INSERT INTO escalations VALUES (?, ?)", (session, summary))

    def escalations(self, session: str) -> list[str]:
        """What waits for a person. Nobody reads it in this demo except the tests."""
        rows = self._db.execute("SELECT summary FROM escalations WHERE session = ?", (session,))
        return [row["summary"] for row in rows]

    def forget(self, session: str) -> None:
        """The chat is over, so its refunds never happened."""
        self._db.execute("DELETE FROM refunds WHERE session = ?", (session,))
        self._db.execute("DELETE FROM escalations WHERE session = ?", (session,))


def phone_of(number: int) -> str:
    """90000 10001 and so on: a valid form for India, and anyone sees that it is invented."""
    return f"90000{10_001 + number}"


def day_in_words(day: datetime, now: datetime) -> str:
    """Models do not know today's date, and customers say "yesterday"."""
    days = (now.date() - day.date()).days
    return {0: "today", 1: "yesterday"}.get(days, f"{days} days ago")
