"""SQLite connection, schema and seed data."""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 1
DEFAULT_DB = "data/expenses.db"
VALID_JOURNAL_MODES = {"WAL", "DELETE", "TRUNCATE", "PERSIST", "MEMORY", "OFF"}

CATEGORIES = [
    "Groceries",
    "Dining",
    "Transport",
    "Fuel",
    "Utilities",
    "Rent",
    "Internet & Phone",
    "Health",
    "Shopping",
    "Entertainment",
    "Education",
    "Household",
    "Gifts & Charity",
    "Travel",
    "Fees & Charges",
    "Other",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    name       TEXT PRIMARY KEY,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS expenses (
    id           INTEGER PRIMARY KEY,
    amount_paisa INTEGER NOT NULL CHECK (amount_paisa > 0),
    merchant     TEXT,
    category     TEXT REFERENCES categories(name),
    spent_on     TEXT NOT NULL,
    note         TEXT,
    created_at   TEXT NOT NULL,
    deleted_at   TEXT
);

CREATE TABLE IF NOT EXISTS tags (
    expense_id INTEGER NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
    tag        TEXT NOT NULL,
    PRIMARY KEY (expense_id, tag)
);

CREATE TABLE IF NOT EXISTS budgets (
    category            TEXT PRIMARY KEY REFERENCES categories(name),
    monthly_limit_paisa INTEGER NOT NULL CHECK (monthly_limit_paisa > 0)
);

CREATE TABLE IF NOT EXISTS recurring (
    id                INTEGER PRIMARY KEY,
    amount_paisa      INTEGER NOT NULL CHECK (amount_paisa > 0),
    merchant          TEXT,
    category          TEXT REFERENCES categories(name),
    day_of_month      INTEGER NOT NULL CHECK (day_of_month BETWEEN 1 AND 31),
    active            INTEGER NOT NULL DEFAULT 1,
    last_posted_month TEXT
);

CREATE TABLE IF NOT EXISTS merchant_hints (
    merchant  TEXT PRIMARY KEY,
    category  TEXT NOT NULL REFERENCES categories(name),
    last_used TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_expenses_spent_on ON expenses(spent_on);
CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category);
"""

_conn: sqlite3.Connection | None = None
_lock = threading.RLock()


def db_path() -> Path:
    return Path(os.environ.get("EXPENSE_TRACKER_DB", DEFAULT_DB))


def backup_dir() -> Path:
    return Path(os.environ.get("EXPENSE_TRACKER_BACKUP_DIR", "backups"))


def _journal_mode() -> str:
    mode = os.environ.get("EXPENSE_TRACKER_JOURNAL", "WAL").upper()
    # Interpolated into a PRAGMA, which cannot be parameterised — allowlist it.
    return mode if mode in VALID_JOURNAL_MODES else "WAL"


def get_conn() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            path = db_path()
            if str(path) != ":memory:":
                path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA journal_mode={_journal_mode()}")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            _initialise(conn)
            _conn = conn
        return _conn


def reset_conn() -> None:
    """Drop the cached connection. Used by tests and after env changes."""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn = None


@contextmanager
def transaction():
    conn = get_conn()
    with _lock:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _initialise(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT OR IGNORE INTO categories (name, sort_order) VALUES (?, ?)",
        [(name, i) for i, name in enumerate(CATEGORIES)],
    )
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.commit()


def category_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT name FROM categories ORDER BY sort_order").fetchall()
    return [row["name"] for row in rows]


def resolve_category(conn: sqlite3.Connection, category: str | None) -> str | None:
    """Match a category case-insensitively; raise with the valid list if unknown."""
    if category is None or str(category).strip() == "":
        return None
    wanted = str(category).strip().lower()
    for name in category_names(conn):
        if name.lower() == wanted:
            return name
    raise ValueError(
        f"Unknown category {category!r}. Valid categories: {', '.join(category_names(conn))}"
    )
