"""Cursor-free pagination helpers for the order list endpoint."""

from __future__ import annotations


def paginate(items: list[int], page: int, per_page: int = 10) -> list[int]:
    """Return one page of items. Pages are 1-indexed."""
    if page < 1:
        raise ValueError("page must be 1 or greater")
    if per_page < 1:
        raise ValueError("per_page must be 1 or greater")
    start = (page - 1) * per_page
    return items[start : start + per_page]


def page_count(total_items: int, per_page: int = 10) -> int:
    """Return the number of pages needed for ``total_items`` items."""
    if per_page < 1:
        raise ValueError("per_page must be 1 or greater")
    return (total_items + per_page - 1) // per_page
