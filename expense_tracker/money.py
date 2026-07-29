"""Money handling. Paisa (integer) in storage, rupees (float) at the tool boundary."""

from __future__ import annotations


def to_paisa(rupees: float | int | str) -> int:
    """Convert a rupee amount to integer paisa. Rejects non-positive amounts."""
    try:
        paisa = round(float(rupees) * 100)
    except (TypeError, ValueError):
        raise ValueError(f"Not a valid amount: {rupees!r}")
    if paisa <= 0:
        raise ValueError(f"Amount must be greater than zero, got {rupees!r}")
    return paisa


def to_rupees(paisa: int) -> float:
    return round(paisa / 100, 2)


def fmt(paisa: int) -> str:
    return f"PKR {paisa / 100:,.2f}"
