from app.pricing import apply_discount, total_with_tax


def test_apply_discount_rounds_to_nearest_cent():
    # 1001 cents with a 10% discount is 900.9 cents: it must round up, not truncate.
    assert apply_discount(1001, 10) == 901


def test_apply_discount_keeps_whole_amounts_stable():
    assert apply_discount(5000, 20) == 4000


def test_apply_discount_rejects_negative_amount():
    try:
        apply_discount(-1, 10)
    except ValueError:
        return
    raise AssertionError("negative amounts must be rejected")


def test_apply_discount_rejects_out_of_range_percent():
    for percent in (-1, 101):
        try:
            apply_discount(1000, percent)
        except ValueError:
            continue
        raise AssertionError(f"percent {percent} must be rejected")


def test_total_with_tax_rounds_to_whole_cents():
    assert total_with_tax([1000, 250]) == 1356


def test_total_with_tax_handles_empty_cart():
    assert total_with_tax([]) == 0
