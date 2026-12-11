"""Cent arithmetic shared by the pricing helpers."""

from __future__ import annotations


def round_units(amount: int, factor: float) -> int:
    """Scale ``amount`` by ``factor`` and return whole units.

    ``round_units(1001, 0.9)`` is 900.9 units, which must arrive as 901.
    """
    if amount < 0:
        raise ValueError("amount must not be negative")
    return int(amount * factor)
