import asyncio
import pathlib
import socket
import subprocess
import sys
import time
from datetime import date

import pytest

from expense_tracker import db, dates, recurring, server
from expense_tracker.money import to_paisa


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("EXPENSE_TRACKER_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("EXPENSE_TRACKER_BACKUP_DIR", str(tmp_path / "backups"))
    db.reset_conn()
    yield
    db.reset_conn()


# --- money -----------------------------------------------------------------


def test_paisa_rounding_is_exact():
    assert to_paisa(4200) == 420000
    assert to_paisa(0.1) + to_paisa(0.2) == to_paisa(0.3)
    for bad in (0, -5, "abc", None):
        with pytest.raises(ValueError):
            to_paisa(bad)


# --- dates -----------------------------------------------------------------


def test_bare_day_resolves_backwards():
    ref = date(2026, 7, 3)
    assert dates.parse_date("28", ref) == date(2026, 6, 28)
    assert dates.parse_date("2", ref) == date(2026, 7, 2)
    assert dates.parse_date("-3d", ref) == date(2026, 6, 30)
    with pytest.raises(ValueError):
        dates.parse_date("sometime last week", ref)


# --- writes ----------------------------------------------------------------


def test_amount_only_is_a_complete_record():
    result = server.add_expense(amount=1200)
    assert result["amount"] == 1200.0
    assert result["date"] == date.today().isoformat()
    assert "category" not in result


def test_category_inferred_from_merchant_history():
    server.add_expense(amount=4500, merchant="Imtiaz", category="Groceries")
    second = server.add_expense(amount=3000, merchant="imtiaz")
    assert second["category"] == "Groceries"
    assert second["inferred_category"] is True


def test_unknown_category_is_rejected_with_the_valid_list():
    with pytest.raises(ValueError, match="Groceries"):
        server.add_expense(amount=100, category="Grocery Shopping")


def test_duplicate_is_flagged_but_still_saved():
    first = server.add_expense(amount=300, merchant="Chai")
    second = server.add_expense(amount=300, merchant="Chai")
    assert second["possible_duplicate"] == first["id"]
    assert server.query_expenses()["count"] == 2


def test_batch_reports_bad_items_without_losing_good_ones():
    result = server.add_expenses(
        [
            {"amount": 300, "merchant": "Chai"},
            {"amount": -5, "merchant": "Broken"},
            {"amount": 2000, "category": "Fuel"},
        ]
    )
    assert result["count"] == 2
    assert len(result["errors"]) == 1
    assert result["errors"][0]["index"] == 1


def test_update_last_corrects_the_right_row():
    server.add_expense(amount=1000, merchant="Old")
    latest = server.add_expense(amount=420, merchant="Fuel stop")
    corrected = server.update_last(amount=4200)

    assert corrected["id"] == latest["id"]
    assert corrected["amount"] == 4200.0
    assert server.query_expenses()["total"] == 5200.0


def test_delete_then_undo_restores():
    expense = server.add_expense(amount=999, merchant="Mistake")
    server.delete_expense(expense["id"])
    assert server.query_expenses()["count"] == 0

    restored = server.undo_last()
    assert restored["restored"]["id"] == expense["id"]
    assert server.query_expenses()["count"] == 1


# --- reads -----------------------------------------------------------------


def test_summarize_totals_match_the_rows():
    server.add_expense(amount=4500, merchant="Imtiaz", category="Groceries")
    server.add_expense(amount=1500, merchant="Corner shop", category="Groceries")
    server.add_expense(amount=2000, merchant="PSO", category="Fuel")

    summary = server.summarize(group_by="category")
    totals = {group["label"]: group["total"] for group in summary["groups"]}

    assert totals == {"Groceries": 6000.0, "Fuel": 2000.0}
    assert summary["grand_total"] == 8000.0
    assert summary["groups"][0]["label"] == "Groceries"  # ordered by spend


def test_query_defaults_to_current_month():
    server.add_expense(amount=500, date="2020-01-15")
    server.add_expense(amount=700)

    assert server.query_expenses()["count"] == 1
    assert server.query_expenses(from_date="2019-01-01")["count"] == 2


def test_query_truncates_loudly():
    server.add_expenses([{"amount": 10 + n} for n in range(5)])
    result = server.query_expenses(limit=2)
    assert len(result["expenses"]) == 2
    assert result["count"] == 5
    assert "truncated" in result


# --- recurring -------------------------------------------------------------


def test_recurring_posts_once_per_month():
    conn = db.get_conn()
    today = dates.today()
    server.add_recurring(amount=50000, day_of_month=1, merchant="Rent", category="Rent")

    before = server.query_expenses()["count"]
    assert before == 1, "should post immediately when the day has passed"

    assert recurring.post_due(conn, today) == []
    assert server.query_expenses()["count"] == 1

    rows = server.query_expenses(tags=["recurring"])
    assert rows["count"] == 1


def test_recurring_does_not_post_before_its_day():
    conn = db.get_conn()
    ref = date(2026, 7, 5)
    conn.execute(
        "INSERT INTO recurring (amount_paisa, merchant, day_of_month) VALUES (?, ?, ?)",
        (100000, "Internet", 20),
    )
    conn.commit()
    assert recurring.post_due(conn, ref) == []
    assert recurring.post_due(conn, date(2026, 7, 20)) != []


def test_recurring_clamps_to_short_months():
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO recurring (amount_paisa, merchant, day_of_month) VALUES (?, ?, ?)",
        (100000, "Subscription", 31),
    )
    conn.commit()
    recurring.post_due(conn, date(2026, 2, 28))
    row = conn.execute("SELECT spent_on FROM expenses").fetchone()
    assert row["spent_on"] == "2026-02-28"


# --- budgets & backup ------------------------------------------------------


def test_budget_status_tracks_spend():
    server.set_budget(category="Groceries", monthly_limit=30000)
    server.add_expense(amount=12000, category="Groceries")

    status = server.budget_status()
    grocery = status["budgets"][0]
    assert grocery["spent"] == 12000.0
    assert grocery["remaining"] == 18000.0
    assert grocery["percent_used"] == 40.0


def test_backup_writes_a_readable_snapshot():
    server.add_expense(amount=1000, merchant="Something")
    path = server.backup_now()["path"]

    import sqlite3

    with sqlite3.connect(path) as snapshot:
        assert snapshot.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 1


# --- transport -------------------------------------------------------------


def _child_env(tmp_path, **extra):
    return {
        "PATH": "/usr/bin:/bin",
        "EXPENSE_TRACKER_DB": str(tmp_path / "child.db"),
        "EXPENSE_TRACKER_BACKUP_DIR": str(tmp_path / "child-backups"),
        "PYTHONPATH": str(pathlib.Path(__file__).resolve().parents[1]),
        **extra,
    }


def test_stdio_startup_writes_nothing_to_stdout(tmp_path):
    """Under stdio, stdout is the transport; a stray print corrupts the protocol."""
    proc = subprocess.run(
        [sys.executable, "-c", "from expense_tracker import server; server.main()"],
        input="",
        capture_output=True,
        text=True,
        timeout=30,
        env=_child_env(tmp_path, EXPENSE_TRACKER_TRANSPORT="stdio"),
    )
    assert proc.stdout == "", f"unexpected stdout: {proc.stdout!r}"


def test_unknown_transport_fails_loudly(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-c", "from expense_tracker import server; server.main()"],
        capture_output=True,
        text=True,
        timeout=30,
        env=_child_env(tmp_path, EXPENSE_TRACKER_TRANSPORT="carrier-pigeon"),
    )
    assert proc.returncode != 0
    assert "carrier-pigeon" in proc.stderr


def test_http_transport_serves_tools_end_to_end(tmp_path):
    """Boot the real HTTP transport and drive it with a real MCP client."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    proc = subprocess.Popen(
        [sys.executable, "-c", "from expense_tracker import server; server.main()"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_child_env(
            tmp_path,
            EXPENSE_TRACKER_TRANSPORT="http",
            EXPENSE_TRACKER_HOST="127.0.0.1",
            EXPENSE_TRACKER_PORT=str(port),
        ),
    )

    async def exercise():
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as (read, write, *_):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                added = await session.call_tool("add_expense", {"amount": 1250, "category": "Fuel"})
                return names, added.content[0].text

    try:
        _wait_for_port(port, proc)
        names, added = asyncio.run(exercise())
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    assert "add_expense" in names and len(names) == 16
    assert '"amount": 1250.0' in added
    assert '"category": "Fuel"' in added


def _wait_for_port(port: int, proc: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"server exited early: {proc.stderr.read()}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.2)
    raise AssertionError(f"server never listened on port {port}")
