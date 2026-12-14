"""Log trimming and extraction, using the recorded Actions logs as input."""

from __future__ import annotations

from pathlib import Path

import pytest

from ci_triage.log_parser import (
    collapse_repeats,
    extract_error_locations,
    extract_failing_tests,
    normalise_log,
    strip_timestamps,
    summarise_errors,
    to_repo_relative,
    trim_log,
)

PRICING_TEST = "tests/test_pricing.py::test_apply_discount_rounds_to_nearest_cent"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-11-18T09:14:06.8841201Z hello\n2026-11-18T09:14:07Z world\n", "hello\nworld\n"),
        ("2026-11-18T09:14:06Z\n", "\n"),
        ("no timestamp here\n", "no timestamp here\n"),
    ],
)
def test_strip_timestamps(raw: str, expected: str) -> None:
    assert strip_timestamps(raw) == expected


def test_normalise_log_removes_colour_codes() -> None:
    assert normalise_log("\x1b[31m2026-11-18T09:14:06.1Z FAILED x\x1b[0m") == "FAILED x"


def test_trim_log_drops_install_noise(tmp_path: Path, fixtures_dir: Path) -> None:
    raw = (fixtures_dir / "run_4821.log").read_text(encoding="utf-8")
    trimmed = trim_log(raw, max_chars=12_000)

    assert len(trimmed) < len(raw)
    assert "Requirement already satisfied" not in trimmed
    assert "Downloading https://github.com" not in trimmed
    assert "Traceback" not in trimmed or "FAILURES" in trimmed  # traceback kept when present
    assert PRICING_TEST in trimmed
    assert "assert 900 == 901" in trimmed


def test_trim_log_marks_elided_gaps() -> None:
    # Two failures far apart: the lines between them must not be sent to the model.
    filler = [f"step {index}: checking module {index}" for index in range(200)]
    raw = "\n".join(
        ["AssertionError: expected 1"] + filler[:100]
        + ["AssertionError: expected 2"] + filler[100:]
    )

    trimmed = trim_log(raw, context=2)

    assert "lines omitted" in trimmed
    assert "AssertionError: expected 1" in trimmed
    assert "AssertionError: expected 2" in trimmed
    assert len(trimmed) < len(raw) / 2


def test_trim_log_handles_empty_input() -> None:
    assert trim_log("") == ""


def test_trim_log_respects_max_chars() -> None:
    raw = "\n".join(f"line {index}: FAILED test_{index}" for index in range(500))
    assert len(trim_log(raw, max_chars=500)) <= 500 + 80


def test_extract_failing_tests_from_recorded_run(fixtures_dir: Path) -> None:
    raw = (fixtures_dir / "run_4821.log").read_text(encoding="utf-8")
    found = extract_failing_tests(raw)
    assert PRICING_TEST in found
    assert "test_apply_discount_rounds_to_nearest_cent" in found


def test_extract_failing_tests_from_pagination_run(fixtures_dir: Path) -> None:
    raw = (fixtures_dir / "run_4822.log").read_text(encoding="utf-8")
    found = extract_failing_tests(raw)
    assert "tests/test_pagination.py::test_first_page_starts_at_the_beginning" in found
    assert len(found) >= 3


def test_extract_failing_tests_from_the_node_run(fixtures_dir: Path) -> None:
    raw = (fixtures_dir / "run_4823.log").read_text(encoding="utf-8")
    assert extract_failing_tests(raw) == ["totalDelay sums every wait it would make"]


def test_extract_failing_tests_understands_go_and_jest() -> None:
    text = (
        "--- FAIL: TestCheckout (0.02s)\n"
        "  ● Cart totals › rounds half up\n"
        "FAILED tests/test_cart.py::test_total - assert 1 == 2\n"
    )
    found = extract_failing_tests(text)
    assert "TestCheckout" in found
    assert any("Cart totals" in item for item in found)
    assert "tests/test_cart.py::test_total" in found


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("tests/test_pricing.py:6: AssertionError", ("tests/test_pricing.py", 6)),
        ('  File "/home/runner/work/app/app/svc.py", line 41, in run', ("/home/runner/work/app/app/svc.py", 41)),
        ("    at Object.<anonymous> (/app/src/cart.js:12:9)", ("/app/src/cart.js", 12)),
    ],
)
def test_extract_error_locations(raw: str, expected: tuple[str, int]) -> None:
    assert extract_error_locations(raw)[0] == expected


def test_summarise_errors_prefers_the_assertion(fixtures_dir: Path) -> None:
    raw = (fixtures_dir / "run_4821.log").read_text(encoding="utf-8")
    errors = summarise_errors(raw)
    assert errors, "the recorded log contains a failing assertion"
    assert not errors[0].startswith("="), "section separators are not error lines"
    assert not errors[0].startswith("_"), "test headers are not error lines"
    assert any("assert 900 == 901" in item for item in errors)


def test_collapse_repeats_shortens_identical_runs() -> None:
    collapsed = collapse_repeats(["a", "b", "b", "b", "c"])
    assert collapsed == ["a", "b  (x3)", "c"]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/home/runner/work/pricing-service/pricing-service/app/pricing.py", "app/pricing.py"),
        ("/workspace/src/cart.js", "src/cart.js"),
        ("./app/pricing.py", "app/pricing.py"),
        ("app/pricing.py", "app/pricing.py"),
        ("tests\\test_pricing.py", "tests/test_pricing.py"),
    ],
)
def test_to_repo_relative(path: str, expected: str) -> None:
    assert to_repo_relative(path) == expected


def test_a_type_checker_error_keeps_the_file_and_line() -> None:
    """mypy and friends name the file only in ``path:line: error:`` lines.

    Without that line the excerpt keeps a stray code fragment and no pointer, so
    the model hunts the repository until it runs out of turns.
    """
    raw = "\n".join([
        "typing: commands[0]> mypy",
        "src/click/core.py:1528: error: Incompatible types in assignment  [assignment]",
        "                        for other in arg_params:",
        "                        ^",
        "Found 1 error in 1 file (checked 29 source files)",
        "##[error]Process completed with exit code 1.",
    ])

    excerpt = trim_log(raw)

    assert "src/click/core.py:1528: error:" in excerpt
    assert ("src/click/core.py", 1528) in extract_error_locations(raw)


def test_a_compiler_error_line_gives_a_repository_path() -> None:
    raw = "src/app.js:12:4: error: 'value' is assigned but never used"
    assert extract_error_locations(raw) == [("src/app.js", 12)]
