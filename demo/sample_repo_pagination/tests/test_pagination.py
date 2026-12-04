from app.pagination import page_count, paginate


def test_first_page_starts_at_the_beginning():
    items = list(range(25))
    assert paginate(items, page=1, per_page=10) == list(range(10))


def test_second_page_returns_the_next_slice():
    items = list(range(25))
    assert paginate(items, page=2, per_page=10) == list(range(10, 20))


def test_last_page_is_partial():
    items = list(range(25))
    assert paginate(items, page=3, per_page=10) == list(range(20, 25))


def test_page_count_rounds_up():
    assert page_count(25, 10) == 3
    assert page_count(20, 10) == 2
