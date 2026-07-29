"""MCP tool surface for the expense tracker.

IMPORTANT: stdout is the MCP transport. Nothing in this process may print to it —
a stray print() corrupts the JSON-RPC stream and the failure is opaque. All logging
goes to stderr, configured in main().
"""

from __future__ import annotations

import calendar
import logging
import os
import sqlite3
import sys
from datetime import date, datetime
from typing import Any

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from . import __version__, backup, dates, db, recurring
from .money import to_paisa, to_rupees

log = logging.getLogger(__name__)
app = MCPServer("expense-tracker", version=__version__)

GROUP_BY = ("category", "merchant", "month", "day", "tag")
DEFAULT_LIMIT = 50


# --------------------------------------------------------------------------- helpers


def _prep() -> sqlite3.Connection:
    """Every tool call starts here: post due recurring items, snapshot once a day."""
    conn = db.get_conn()
    recurring.post_due(conn)
    backup.maybe_daily(conn)
    return conn


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _tags_for(conn: sqlite3.Connection, expense_ids: list[int]) -> dict[int, list[str]]:
    if not expense_ids:
        return {}
    placeholders = ",".join("?" * len(expense_ids))
    rows = conn.execute(
        f"SELECT expense_id, tag FROM tags WHERE expense_id IN ({placeholders}) ORDER BY tag",
        expense_ids,
    ).fetchall()
    grouped: dict[int, list[str]] = {}
    for row in rows:
        grouped.setdefault(row["expense_id"], []).append(row["tag"])
    return grouped


def _shape(row: sqlite3.Row, tags: list[str] | None = None) -> dict[str, Any]:
    """Compact record — null fields are omitted to keep responses cheap in context."""
    record: dict[str, Any] = {
        "id": row["id"],
        "amount": to_rupees(row["amount_paisa"]),
        "date": row["spent_on"],
    }
    if row["merchant"]:
        record["merchant"] = row["merchant"]
    if row["category"]:
        record["category"] = row["category"]
    if row["note"]:
        record["note"] = row["note"]
    if tags:
        record["tags"] = tags
    return record


def _fetch(conn: sqlite3.Connection, where: list[str], params: list[Any], limit: int | None):
    clause = " AND ".join(["deleted_at IS NULL", *where])
    sql = f"SELECT * FROM expenses WHERE {clause} ORDER BY spent_on DESC, id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    rows = conn.execute(sql, params).fetchall()
    tags = _tags_for(conn, [row["id"] for row in rows])
    return [_shape(row, tags.get(row["id"])) for row in rows]


def _get_expense(conn: sqlite3.Connection, expense_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM expenses WHERE id = ? AND deleted_at IS NULL", (expense_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"No active expense with id {expense_id}.")
    return row


def _set_tags(conn: sqlite3.Connection, expense_id: int, tags: list[str] | None) -> None:
    if tags is None:
        return
    conn.execute("DELETE FROM tags WHERE expense_id = ?", (expense_id,))
    cleaned = {str(t).strip().lower() for t in tags if str(t).strip()}
    conn.executemany(
        "INSERT OR IGNORE INTO tags (expense_id, tag) VALUES (?, ?)",
        [(expense_id, tag) for tag in sorted(cleaned)],
    )


def _remember_merchant(conn: sqlite3.Connection, merchant: str | None, category: str | None) -> None:
    if not merchant or not category:
        return
    conn.execute(
        """
        INSERT INTO merchant_hints (merchant, category, last_used) VALUES (?, ?, ?)
        ON CONFLICT(merchant) DO UPDATE SET category = excluded.category,
                                            last_used = excluded.last_used
        """,
        (merchant.strip().lower(), category, _now()),
    )


def _infer_category(conn: sqlite3.Connection, merchant: str | None) -> str | None:
    if not merchant:
        return None
    row = conn.execute(
        "SELECT category FROM merchant_hints WHERE merchant = ?", (merchant.strip().lower(),)
    ).fetchone()
    return row["category"] if row else None


def _find_duplicate(
    conn: sqlite3.Connection, paisa: int, merchant: str | None, spent_on: str, exclude_id: int
) -> int | None:
    row = conn.execute(
        """
        SELECT id FROM expenses
        WHERE deleted_at IS NULL AND amount_paisa = ? AND spent_on = ? AND id != ?
          AND IFNULL(LOWER(merchant), '') = IFNULL(LOWER(?), '')
        LIMIT 1
        """,
        (paisa, spent_on, exclude_id, merchant),
    ).fetchone()
    return row["id"] if row else None


def _insert(
    conn: sqlite3.Connection,
    amount: float,
    merchant: str | None = None,
    category: str | None = None,
    date_: str | None = None,
    note: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    paisa = to_paisa(amount)
    merchant = merchant.strip() if merchant and merchant.strip() else None
    spent_on = dates.parse_date(date_).isoformat()

    resolved = db.resolve_category(conn, category)
    inferred = False
    if resolved is None:
        resolved = _infer_category(conn, merchant)
        inferred = resolved is not None

    cursor = conn.execute(
        """
        INSERT INTO expenses (amount_paisa, merchant, category, spent_on, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (paisa, merchant, resolved, spent_on, note or None, _now()),
    )
    expense_id = cursor.lastrowid
    _set_tags(conn, expense_id, tags)
    if not inferred:
        _remember_merchant(conn, merchant, resolved)

    row = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    record = _shape(row, _tags_for(conn, [expense_id]).get(expense_id))
    if inferred:
        record["inferred_category"] = True

    duplicate = _find_duplicate(conn, paisa, merchant, spent_on, expense_id)
    if duplicate is not None:
        # Recorded anyway — two identical small purchases in a day is normal.
        record["possible_duplicate"] = duplicate

    return record


# ------------------------------------------------------------------------- write tools


@app.tool()
def add_expense(
    amount: float,
    merchant: str | None = None,
    category: str | None = None,
    date: str | None = None,
    note: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Log an expense in PKR. Only `amount` is required.

    `date` accepts YYYY-MM-DD, 'today', 'yesterday', '-3d', or a day number; it
    defaults to today. When `category` is omitted it is inferred from previous
    expenses at the same merchant. The returned record reflects what was actually
    saved, including anything inferred.
    """
    _prep()
    with db.transaction() as conn:
        return _insert(conn, amount, merchant, category, date, note, tags)


@app.tool()
def add_expenses(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Log several expenses at once. Each item takes the same fields as add_expense.

    Items are validated individually: a bad entry is reported in `errors` while the
    rest still save.
    """
    saved, errors = [], []
    _prep()
    with db.transaction() as conn:
        for index, item in enumerate(items):
            try:
                saved.append(
                    _insert(
                        conn,
                        item["amount"],
                        item.get("merchant"),
                        item.get("category"),
                        item.get("date"),
                        item.get("note"),
                        item.get("tags"),
                    )
                )
            except (ValueError, KeyError, TypeError) as exc:
                errors.append({"index": index, "item": item, "error": str(exc)})
    result: dict[str, Any] = {"saved": saved, "count": len(saved)}
    if errors:
        result["errors"] = errors
    return result


@app.tool()
def update_expense(
    id: int,
    amount: float | None = None,
    merchant: str | None = None,
    category: str | None = None,
    date: str | None = None,
    note: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Edit an expense. Omitted fields are left alone; pass "" to clear a text field."""
    _prep()
    with db.transaction() as conn:
        _get_expense(conn, id)

        updates: dict[str, Any] = {}
        if amount is not None:
            updates["amount_paisa"] = to_paisa(amount)
        if merchant is not None:
            updates["merchant"] = merchant.strip() or None
        if category is not None:
            updates["category"] = db.resolve_category(conn, category)
        if date is not None:
            updates["spent_on"] = dates.parse_date(date).isoformat()
        if note is not None:
            updates["note"] = note.strip() or None

        if updates:
            assignments = ", ".join(f"{column} = ?" for column in updates)
            conn.execute(
                f"UPDATE expenses SET {assignments} WHERE id = ?", [*updates.values(), id]
            )
        _set_tags(conn, id, tags)

        row = _get_expense(conn, id)
        _remember_merchant(conn, row["merchant"], row["category"])
        return _shape(row, _tags_for(conn, [id]).get(id))


@app.tool()
def update_last(
    amount: float | None = None,
    merchant: str | None = None,
    category: str | None = None,
    date: str | None = None,
    note: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Correct the most recently logged expense without needing its id."""
    conn = _prep()
    row = conn.execute(
        "SELECT id FROM expenses WHERE deleted_at IS NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        raise ValueError("No expenses logged yet.")
    return update_expense(row["id"], amount, merchant, category, date, note, tags)


@app.tool()
def delete_expense(id: int) -> dict[str, Any]:
    """Delete an expense. Soft delete — undo_last() restores it."""
    _prep()
    with db.transaction() as conn:
        row = _get_expense(conn, id)
        conn.execute("UPDATE expenses SET deleted_at = ? WHERE id = ?", (_now(), id))
        return {"deleted": _shape(row, _tags_for(conn, [id]).get(id))}


@app.tool()
def undo_last() -> dict[str, Any]:
    """Restore the most recently deleted expense."""
    _prep()
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM expenses WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC, id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise ValueError("Nothing to undo — no deleted expenses.")
        conn.execute("UPDATE expenses SET deleted_at = NULL WHERE id = ?", (row["id"],))
        return {"restored": _shape(row, _tags_for(conn, [row["id"]]).get(row["id"]))}


# -------------------------------------------------------------------------- read tools


@app.tool()
def list_categories() -> list[str]:
    """The valid category names. Expenses must use one of these."""
    return db.category_names(_prep())


@app.tool()
def query_expenses(
    from_date: str | None = None,
    to_date: str | None = None,
    category: str | None = None,
    merchant: str | None = None,
    min_amount: float | None = None,
    max_amount: float | None = None,
    tags: list[str] | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """List individual expenses. Defaults to the current month.

    For totals use summarize() instead — it is far cheaper than adding up rows here.
    """
    conn = _prep()

    if from_date is None and to_date is None:
        start, end = dates.period_range("this_month")
    else:
        start = dates.parse_date(from_date) if from_date else date(1970, 1, 1)
        end = dates.parse_date(to_date) if to_date else dates.today()

    where = ["spent_on BETWEEN ? AND ?"]
    params: list[Any] = [start.isoformat(), end.isoformat()]

    if category:
        where.append("category = ?")
        params.append(db.resolve_category(conn, category))
    if merchant:
        where.append("LOWER(merchant) LIKE ?")
        params.append(f"%{merchant.strip().lower()}%")
    # Bounds are filters, not amounts — zero is meaningful here, so don't use to_paisa.
    if min_amount is not None:
        where.append("amount_paisa >= ?")
        params.append(round(float(min_amount) * 100))
    if max_amount is not None:
        where.append("amount_paisa <= ?")
        params.append(round(float(max_amount) * 100))
    if tags:
        cleaned = [str(t).strip().lower() for t in tags if str(t).strip()]
        if cleaned:
            placeholders = ",".join("?" * len(cleaned))
            where.append(f"id IN (SELECT expense_id FROM tags WHERE tag IN ({placeholders}))")
            params.extend(cleaned)

    clause = " AND ".join(["deleted_at IS NULL", *where])
    totals = conn.execute(
        f"SELECT COUNT(*) AS n, IFNULL(SUM(amount_paisa), 0) AS total FROM expenses WHERE {clause}",
        params,
    ).fetchone()

    expenses = _fetch(conn, where, params, limit)
    result = {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "count": totals["n"],
        "total": to_rupees(totals["total"]),
        "expenses": expenses,
    }
    if totals["n"] > len(expenses):
        result["truncated"] = f"showing {len(expenses)} of {totals['n']}; raise `limit` for more"
    return result


@app.tool()
def summarize(
    group_by: str = "category",
    period: str = "this_month",
    from_date: str | None = None,
    to_date: str | None = None,
) -> dict[str, Any]:
    """Spending totals, pre-computed. Never sum expenses by hand — call this.

    `group_by` is one of category, merchant, month, day, tag.
    `period` is one of this_month, last_month, ytd, all; from_date/to_date override it.
    """
    conn = _prep()
    if group_by not in GROUP_BY:
        raise ValueError(f"group_by must be one of: {', '.join(GROUP_BY)}")

    if from_date or to_date:
        start = dates.parse_date(from_date) if from_date else date(1970, 1, 1)
        end = dates.parse_date(to_date) if to_date else dates.today()
    else:
        start, end = dates.period_range(period)

    params: list[Any] = [start.isoformat(), end.isoformat()]
    if group_by == "tag":
        sql = """
            SELECT t.tag AS label, SUM(e.amount_paisa) AS total, COUNT(*) AS n
            FROM expenses e JOIN tags t ON t.expense_id = e.id
            WHERE e.deleted_at IS NULL AND e.spent_on BETWEEN ? AND ?
            GROUP BY t.tag ORDER BY total DESC
        """
    else:
        column = {
            "category": "IFNULL(category, 'Uncategorised')",
            "merchant": "IFNULL(merchant, 'Unknown')",
            "month": "substr(spent_on, 1, 7)",
            "day": "spent_on",
        }[group_by]
        order = "label" if group_by in ("month", "day") else "total DESC"
        sql = f"""
            SELECT {column} AS label, SUM(amount_paisa) AS total, COUNT(*) AS n
            FROM expenses
            WHERE deleted_at IS NULL AND spent_on BETWEEN ? AND ?
            GROUP BY label ORDER BY {order}
        """

    rows = conn.execute(sql, params).fetchall()
    groups = [
        {"label": row["label"], "total": to_rupees(row["total"]), "count": row["n"]}
        for row in rows
    ]
    return {
        "group_by": group_by,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "grand_total": to_rupees(sum(row["total"] for row in rows)) if rows else 0.0,
        "groups": groups,
    }


@app.tool()
def search_expenses(text: str, limit: int = 20) -> dict[str, Any]:
    """Free-text search across merchant and note, over all time."""
    conn = _prep()
    pattern = f"%{text.strip().lower()}%"
    expenses = _fetch(
        conn,
        ["(LOWER(IFNULL(merchant, '')) LIKE ? OR LOWER(IFNULL(note, '')) LIKE ?)"],
        [pattern, pattern],
        limit,
    )
    return {"query": text, "count": len(expenses), "expenses": expenses}


# ------------------------------------------------------------------- budgets & recurring


@app.tool()
def set_budget(category: str, monthly_limit: float) -> dict[str, Any]:
    """Set a monthly spending limit in PKR for a category."""
    _prep()
    with db.transaction() as conn:
        name = db.resolve_category(conn, category)
        if name is None:
            raise ValueError("A category is required.")
        conn.execute(
            """
            INSERT INTO budgets (category, monthly_limit_paisa) VALUES (?, ?)
            ON CONFLICT(category) DO UPDATE SET monthly_limit_paisa = excluded.monthly_limit_paisa
            """,
            (name, to_paisa(monthly_limit)),
        )
        return {"category": name, "monthly_limit": to_rupees(to_paisa(monthly_limit))}


@app.tool()
def budget_status(month: str | None = None) -> dict[str, Any]:
    """Budget vs. actual for a month ('YYYY-MM', default current), with burn pace."""
    conn = _prep()
    year, month_num = dates.parse_month(month)
    start, end = dates.month_bounds(year, month_num)
    today = dates.today()

    is_current = (year, month_num) == (today.year, today.month)
    days_in_month = calendar.monthrange(year, month_num)[1]
    days_elapsed = today.day if is_current else days_in_month
    days_left = days_in_month - today.day if is_current else 0

    rows = conn.execute(
        """
        SELECT b.category, b.monthly_limit_paisa AS limit_paisa,
               IFNULL((SELECT SUM(amount_paisa) FROM expenses e
                       WHERE e.deleted_at IS NULL AND e.category = b.category
                         AND e.spent_on BETWEEN ? AND ?), 0) AS spent_paisa
        FROM budgets b ORDER BY b.category
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchall()

    budgets = []
    for row in rows:
        spent, cap = row["spent_paisa"], row["limit_paisa"]
        expected = cap * days_elapsed / days_in_month
        budgets.append(
            {
                "category": row["category"],
                "limit": to_rupees(cap),
                "spent": to_rupees(spent),
                "remaining": to_rupees(cap - spent),
                "percent_used": round(spent / cap * 100, 1),
                "pace": "over" if spent > cap else ("ahead" if spent > expected else "on_track"),
            }
        )

    return {
        "month": f"{year:04d}-{month_num:02d}",
        "days_left": days_left,
        "budgets": budgets,
    }


@app.tool()
def add_recurring(
    amount: float,
    day_of_month: int,
    merchant: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """Add a monthly recurring expense (rent, internet, subscriptions).

    It posts itself on `day_of_month` each month, tagged 'recurring'. A day past the
    end of a short month posts on that month's last day. If the day has already
    passed this month, it posts immediately.
    """
    _prep()
    with db.transaction() as conn:
        if not 1 <= int(day_of_month) <= 31:
            raise ValueError("day_of_month must be between 1 and 31.")
        cursor = conn.execute(
            """
            INSERT INTO recurring (amount_paisa, merchant, category, day_of_month)
            VALUES (?, ?, ?, ?)
            """,
            (
                to_paisa(amount),
                merchant.strip() if merchant and merchant.strip() else None,
                db.resolve_category(conn, category),
                int(day_of_month),
            ),
        )
        posted = recurring.post_due(conn)
        return {
            "id": cursor.lastrowid,
            "amount": to_rupees(to_paisa(amount)),
            "day_of_month": int(day_of_month),
            "merchant": merchant,
            "category": db.resolve_category(conn, category),
            "posted_now": posted,
        }


@app.tool()
def list_recurring() -> list[dict[str, Any]]:
    """All active recurring expenses."""
    conn = _prep()
    rows = conn.execute(
        "SELECT * FROM recurring WHERE active = 1 ORDER BY day_of_month"
    ).fetchall()
    return [
        {
            "id": row["id"],
            "amount": to_rupees(row["amount_paisa"]),
            "day_of_month": row["day_of_month"],
            "merchant": row["merchant"],
            "category": row["category"],
            "last_posted_month": row["last_posted_month"],
        }
        for row in rows
    ]


@app.tool()
def delete_recurring(id: int) -> dict[str, Any]:
    """Stop a recurring expense. Already-posted expenses are left in place."""
    _prep()
    with db.transaction() as conn:
        cursor = conn.execute("UPDATE recurring SET active = 0 WHERE id = ? AND active = 1", (id,))
        if cursor.rowcount == 0:
            raise ValueError(f"No active recurring expense with id {id}.")
        return {"stopped": id}


@app.tool()
def backup_now() -> dict[str, Any]:
    """Write a consistent snapshot of the database to the backups directory."""
    conn = _prep()
    return {"path": backup.snapshot(conn)}


def main() -> None:
    # stderr only — under the stdio transport, stdout carries the MCP protocol.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    transport = os.environ.get("EXPENSE_TRACKER_TRANSPORT", "http").strip().lower()
    if transport == "stdio":
        app.run(transport="stdio")
        return
    if transport not in ("http", "streamable-http"):
        raise SystemExit(
            f"Unknown EXPENSE_TRACKER_TRANSPORT {transport!r}. Use 'http' or 'stdio'."
        )

    # Defaults to loopback. The container overrides this to 0.0.0.0 and publishes the
    # port on 127.0.0.1 only — the endpoint is unauthenticated, so it must not reach
    # the network.
    host = os.environ.get("EXPENSE_TRACKER_HOST", "127.0.0.1")
    port = int(os.environ.get("EXPENSE_TRACKER_PORT", "8000"))
    allowed = [
        entry.strip()
        for entry in os.environ.get(
            "EXPENSE_TRACKER_ALLOWED_HOSTS", f"localhost:{port},127.0.0.1:{port}"
        ).split(",")
        if entry.strip()
    ]

    log.info("expense-tracker listening on http://%s:%s/mcp", host, port)
    app.run(
        transport="streamable-http",
        host=host,
        port=port,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed,
            allowed_origins=[f"http://{entry}" for entry in allowed],
        ),
    )


if __name__ == "__main__":
    main()
