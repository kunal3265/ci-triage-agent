"""Order pricing helpers."""

from __future__ import annotations

DEFAULT_TAX_PERCENT = 8.5


def apply_discount(amount_cents: int, percent: float) -> int:
    """Return the amount after a percentage discount, rounded to the nearest cent."""
    if amount_cents < 0:
        raise ValueError("amount_cents must not be negative")
    if not 0 <= percent <= 100:
        raise ValueError("percent must be between 0 and 100")
    return round(amount_cents * (1 - percent / 100))


def total_with_tax(line_items: list[int], tax_percent: float = DEFAULT_TAX_PERCENT) -> int:
    """Return the taxed total for a list of line totals in cents."""
    if not line_items:
        return 0
    subtotal = sum(line_items)
    return int(round(subtotal * (1 + tax_percent / 100)))
