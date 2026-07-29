"""Lazy posting of recurring expenses.

Runs on every tool call rather than on a schedule. `last_posted_month` makes it
idempotent: an item posts at most once per calendar month no matter how often
this is called.
"""

from __future__ import annotations

import calendar
import sqlite3
from datetime import date, datetime

from . import dates


def post_due(conn: sqlite3.Connection, ref: date | None = None) -> list[int]:
    """Post every active recurring item now due this month. Returns new expense ids."""
    ref = ref or dates.today()
    current_month = f"{ref.year:04d}-{ref.month:02d}"
    last_day = calendar.monthrange(ref.year, ref.month)[1]

    due = conn.execute(
        """
        SELECT * FROM recurring
        WHERE active = 1
          AND (last_posted_month IS NULL OR last_posted_month < ?)
        """,
        (current_month,),
    ).fetchall()

    created: list[int] = []
    now = datetime.now().isoformat(timespec="seconds")

    for item in due:
        # A day_of_month of 31 lands on the 30th in a 30-day month.
        post_day = min(item["day_of_month"], last_day)
        if post_day > ref.day:
            continue

        spent_on = date(ref.year, ref.month, post_day).isoformat()
        cursor = conn.execute(
            """
            INSERT INTO expenses (amount_paisa, merchant, category, spent_on, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                item["amount_paisa"],
                item["merchant"],
                item["category"],
                spent_on,
                "Auto-posted recurring expense",
                now,
            ),
        )
        expense_id = cursor.lastrowid
        conn.execute("INSERT INTO tags (expense_id, tag) VALUES (?, 'recurring')", (expense_id,))
        conn.execute(
            "UPDATE recurring SET last_posted_month = ? WHERE id = ?",
            (current_month, item["id"]),
        )
        created.append(expense_id)

    if created:
        conn.commit()
    return created
