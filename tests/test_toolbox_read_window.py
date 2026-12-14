"""Reading a large file must show the part the log points at."""

from __future__ import annotations

import types

from ci_triage.config import Settings
from ci_triage.toolbox import TriageToolbox


def _toolbox(content: str, log: str) -> TriageToolbox:
    return TriageToolbox(
        context=types.SimpleNamespace(log_excerpt=log),
        settings=Settings(_env_file=None),
        read_file=lambda _path: content,
        search_files=lambda _query, _limit: [],
        workspace_provider=lambda: None,  # type: ignore[arg-type,return-value]
        sandbox=types.SimpleNamespace(name="fake"),
    )


def test_a_large_file_is_read_around_the_line_the_log_names() -> None:
    content = "\n".join(f"line {number}" for number in range(1, 401))
    toolbox = _toolbox(content, "src/click/core.py:300: error: no overload matches")

    payload = toolbox.read_repository_file("src/click/core.py")

    assert "300 | line 300" in payload
    assert "1 | line 1" not in payload
    assert "the log points at line 300" in payload


def test_a_small_file_is_returned_whole() -> None:
    content = "a\nb\nc"
    toolbox = _toolbox(content, "app/pricing.py:2: error: bad value")

    payload = toolbox.read_repository_file("app/pricing.py")

    assert "1 | a" in payload
    assert "3 | c" in payload


def test_a_path_search_with_no_match_says_it_searches_paths() -> None:
    toolbox = _toolbox("x", "")

    payload = toolbox.search_repository("arg_params")

    assert "file paths only" in payload
