"""Hot backups via VACUUM INTO.

`cp` on a live SQLite file can capture a torn write; VACUUM INTO produces a
consistent snapshot while the database stays open.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import date

from . import db, dates

log = logging.getLogger(__name__)

KEEP_SNAPSHOTS = 14


def snapshot(conn: sqlite3.Connection, ref: date | None = None) -> str:
    ref = ref or dates.today()
    directory = db.backup_dir()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"expenses-{ref.isoformat()}.sqlite"

    if target.exists():
        target.unlink()
    # VACUUM cannot run inside a transaction; close any open one first.
    conn.commit()
    conn.execute("VACUUM INTO ?", (str(target),))

    _prune(directory)
    return str(target)


def maybe_daily(conn: sqlite3.Connection, ref: date | None = None) -> None:
    """Snapshot once per day, on the first tool call of that day."""
    ref = ref or dates.today()
    today_iso = ref.isoformat()
    row = conn.execute("SELECT value FROM meta WHERE key = 'last_backup'").fetchone()
    if row and row["value"] == today_iso:
        return
    try:
        snapshot(conn, ref)
    except sqlite3.Error as exc:
        # A failing backup must never block expense logging.
        log.warning("Daily backup failed: %s", exc)
        return
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('last_backup', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (today_iso,),
    )
    conn.commit()


def _prune(directory) -> None:
    snapshots = sorted(directory.glob("expenses-*.sqlite"))
    for stale in snapshots[:-KEEP_SNAPSHOTS]:
        stale.unlink(missing_ok=True)
