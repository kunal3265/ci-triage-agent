"""Rounding of scaled cent amounts."""

from __future__ import annotations

import pytest

from ci_triage.rounding import round_units


def test_a_fractional_result_rounds_up() -> None:
    # 1001 * 0.9 = 900.9, so the nearest whole unit is 901.
    assert round_units(1001, 0.9) == 901


def test_a_fractional_result_rounds_down() -> None:
    assert round_units(1002, 0.9) == 902


def test_zero_stays_zero() -> None:
    assert round_units(0, 0.5) == 0


def test_a_negative_amount_is_refused() -> None:
    with pytest.raises(ValueError):
        round_units(-1, 0.5)
