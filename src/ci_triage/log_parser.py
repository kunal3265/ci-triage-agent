"""Turn a 20,000 line Actions log into the few hundred lines that matter.

Build logs are mostly noise: download progress, cached layers, thousands of
passing tests. Sending that to a model is slow, expensive and measurably worse
than sending a focused excerpt, so this module scores every line, keeps a
window around the interesting ones and reports the failing test identifiers.
"""

from __future__ import annotations

import re

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# GitHub Actions prefixes every log line with an RFC 3339 timestamp. Every pattern
# below is anchored at the start of the line, so the prefix is removed first;
# without this, pytest/jest output in a real Actions log matches nothing.
_TIMESTAMP = re.compile(r"(?m)^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z[ \t]?")

_NOISE = (
    re.compile(r"^\s*\d+%\|"),
    re.compile(r"^\s*Downloading\s"),
    re.compile(r"^\s*Collecting\s"),
    re.compile(r"^\s*(?:Requirement already satisfied|Using cached)"),
    re.compile(r"^[=─━\-]{20,}$"),
    re.compile(r"^\s*(?:npm WARN|added \d+ packages|found 0 vulnerabilities)"),
    re.compile(r"^\s*##\[group\]|^\s*##\[endgroup\]"),
    re.compile(r"^\s*Received \d+ bytes|^\s*Resolving deltas"),
)

_SIGNALS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"Traceback \(most recent call last\)"), 10),
    (re.compile(r'^\s*File "[^"]+", line \d+'), 7),
    (re.compile(r"^E\s{3,}\S"), 6),
    (re.compile(r"^\s*E\s+\S"), 5),
    (re.compile(r"\bAssertionError\b"), 8),
    (re.compile(r"^(?:[A-Za-z_][\w.]*)(?:Error|Exception)\b"), 8),
    (re.compile(r"^FAILED\s+\S+"), 10),
    (re.compile(r"^ERROR\s+\S+"), 8),
    (re.compile(r"^=+\s+(?:FAILURES|ERRORS|short test summary info)\s+=+", re.I), 9),
    (re.compile(r"^_{3,}\s+\S+\s+_{3,}$"), 9),
    (re.compile(r"##\[error\]"), 9),
    (re.compile(r"^npm ERR!"), 8),
    (re.compile(r"error TS\d+"), 8),
    (re.compile(r"^\s*--- FAIL: \S+"), 9),
    (re.compile(r"^\s*panic: "), 9),
    (re.compile(r"^\s*✕\s"), 6),
    (re.compile(r"^\s*●\s"), 6),
    (re.compile(r"\b(?:ModuleNotFoundError|ImportError|cannot import name)\b"), 8),
    (re.compile(r"\b(?:Dockerfile|permission denied|No such file or directory)\b"), 4),
    (re.compile(r"\b(?:Connection refused|timed out|TimeoutError|deadlock detected)\b"), 6),
    (re.compile(r"\b(?:cancel(?:l)?ing statement due to|remaining connection slots|too many clients)\b"), 7),
    (re.compile(r"^\s*at\s+\S+\s+\(.*:\d+:\d+\)"), 5),
    # Compiler and type-checker output (mypy, ruff, gcc, eslint): the only line that
    # names the file and line is "path:line: error: ...". Without it the excerpt
    # keeps the traceback-like context but loses the pointer to the file.
    (re.compile(r"^[^\s:][^:\n]*:\d+(?::\d+)?:\s+(?:error|fatal error|warning)\b"), 9),
    (re.compile(r"\bexit code \d+\b", re.I), 3),
)

_PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR)\s+(\S+?)(?:\s+-\s+(.*))?$")
_PYTEST_HEADER = re.compile(r"^_{3,}\s+(\S+)\s+_{3,}$")
_JEST_FAIL = re.compile(r"^\s*(?:●|✕|×)\s+(.+?)(?:\s+›\s+.*)?$")
_GO_FAIL = re.compile(r"^\s*--- FAIL: (\S+)")
# TAP, which is what ``node --test`` writes when stdout is not a terminal.
_TAP_FAIL = re.compile(r"^not ok \d+ - (.+)$")
_PY_LOCATION = re.compile(r'^\s*File "([^"]+)", line (\d+)')
_COMPILER_LOCATION = re.compile(r"^([^\s:][^:\n]*):(\d+)(?::\d+)?:\s+(?:error|fatal error|warning)\b")
# pytest's short traceback form: ``tests/test_pricing.py:6: AssertionError``
_PY_SHORT_LOCATION = re.compile(r"^([\w./\-]+\.\w+):(\d+):\s+\w*(?:Error|Exception)\b")
_JS_LOCATION = re.compile(r"\(([\w./\-@]+\.\w+):(\d+):\d+\)")
_STACK_LOCATION = re.compile(r"^\s*at\s+(?:.*\s\()?([\w./\-@]+\.\w+):(\d+)")


def strip_ansi(text: str) -> str:
    """Remove terminal colour and cursor sequences."""
    return _ANSI.sub("", text)


def strip_timestamps(text: str) -> str:
    """Remove the ``2026-01-01T00:00:00.0000000Z `` prefix Actions adds to each line."""
    return _TIMESTAMP.sub("", text)


def normalise_log(text: str) -> str:
    """Strip ANSI codes and Actions timestamps, and normalise line endings."""
    cleaned = strip_timestamps(strip_ansi(text))
    return cleaned.replace("\r\n", "\n").replace("\r", "\n")


def _is_noise(line: str) -> bool:
    return any(pattern.search(line) for pattern in _NOISE)


def _score(line: str) -> int:
    return sum(weight for pattern, weight in _SIGNALS if pattern.search(line))


def collapse_repeats(lines: list[str], threshold: int = 3) -> list[str]:
    """Collapse runs of identical lines into ``line  (xN)``."""
    out: list[str] = []
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        run = 1
        while index + run < total and lines[index + run] == line:
            run += 1
        if run >= threshold and line.strip():
            out.append(f"{line}  (x{run})")
        else:
            out.extend([line] * run)
        index += run
    return out


def trim_log(
    raw: str,
    max_chars: int = 12_000,
    context: int = 6,
    max_anchors: int = 60,
) -> str:
    """Return the highest-signal excerpt of a build log.

    High signal lines are kept with ``context`` lines of surrounding context.
    Gaps between kept blocks collapse into a single ``[... n lines omitted ...]``
    marker so the model can tell that it is reading an excerpt.
    """
    if not raw:
        return ""

    text = normalise_log(raw)
    lines = [line.rstrip() for line in text.split("\n")]
    lines = collapse_repeats([line for line in lines if not _is_noise(line)])

    scored = [(_score(line), index) for index, line in enumerate(lines)]
    anchors = [index for score, index in scored if score > 0]
    if len(anchors) > max_anchors:
        # Keep the strongest anchors, then restore document order.
        ranked = sorted(scored, key=lambda item: (-item[0], item[1]))
        anchors = sorted(index for score, index in ranked[:max_anchors] if score > 0)

    if not anchors:
        head = lines[:40]
        tail = lines[-120:] if len(lines) > 160 else []
        excerpt = head + (["[... truncated ...]"] if tail else []) + tail
        return _truncate("\n".join(excerpt), max_chars)

    keep: set[int] = set()
    for anchor in anchors:
        keep.update(range(max(0, anchor - context), min(len(lines), anchor + context + 1)))

    out: list[str] = []
    previous: int | None = None
    for index in sorted(keep):
        if previous is not None and index > previous + 1:
            out.append(f"[... {index - previous - 1} lines omitted ...]")
        out.append(lines[index])
        previous = index

    return _truncate("\n".join(out), max_chars)


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    head_size = max_chars // 3
    tail_size = max_chars - head_size
    omitted = len(text) - head_size - tail_size
    return f"{text[:head_size]}\n[... {omitted} characters omitted ...]\n{text[-tail_size:]}"


def extract_failing_tests(text: str) -> list[str]:
    """Collect test identifiers from pytest, jest/vitest, TAP and Go output."""
    if not text:
        return []

    found: list[str] = []

    def add(value: str) -> None:
        cleaned = value.strip().strip("`'\"")
        if cleaned and cleaned not in found:
            found.append(cleaned)

    for line in normalise_log(text).split("\n"):
        stripped = line.strip()
        if match := _PYTEST_FAILED.match(stripped):
            add(match.group(1))
            continue
        if match := _PYTEST_HEADER.match(stripped):
            add(match.group(1))
            continue
        if match := _GO_FAIL.match(stripped):
            add(match.group(1))
            continue
        if match := _TAP_FAIL.match(stripped):
            add(match.group(1))
            continue
        if match := _JEST_FAIL.match(line):
            add(match.group(1))
    return found


def extract_error_locations(text: str) -> list[tuple[str, int | None]]:
    """Collect ``(path, line)`` pairs from Python and JavaScript stack traces."""
    locations: list[tuple[str, int | None]] = []
    for line in normalise_log(text).split("\n"):
        if match := _PY_LOCATION.match(line):
            entry = (match.group(1), int(match.group(2)))
        elif match := _PY_SHORT_LOCATION.match(line.strip()):
            entry = (match.group(1), int(match.group(2)))
        elif match := _JS_LOCATION.search(line):
            entry = (match.group(1), int(match.group(2)))
        elif match := _STACK_LOCATION.match(line):
            entry = (match.group(1), int(match.group(2)))
        elif match := _COMPILER_LOCATION.match(line.strip()):
            entry = (match.group(1), int(match.group(2)))
        else:
            continue
        if entry not in locations:
            locations.append(entry)
    return locations


_CI_PREFIX = re.compile(r"^(?:/[^/]+)+?/([^/]+)/\1/")
_ABSOLUTE_PREFIXES = ("/workspace/", "/builds/", "/github/workspace/", "/usr/src/app/")


def to_repo_relative(path: str) -> str:
    """Convert a runner-absolute path into a repository-relative one.

    ``/home/runner/work/pricing-service/pricing-service/app/pricing.py`` becomes
    ``app/pricing.py``; paths that are already relative are returned unchanged.
    """
    value = path.strip().replace("\\", "/")
    if not value:
        return value

    if match := _CI_PREFIX.match(value):
        return value[match.end():]
    for prefix in _ABSOLUTE_PREFIXES:
        if prefix in value:
            return value.split(prefix, 1)[1]
    if value.startswith("./"):
        return value[2:]
    return value.lstrip("/") if not re.match(r"^[A-Za-z]:/", value) else value


_PYTEST_DETAIL = re.compile(r"^E\s{2,}")

_SUMMARY_EXCLUDE = re.compile(
    r"^(?:=+.*|-{3,}.*|collected \d+ items|Post job cleanup|Cleaning up|Finishing|"
    r"\d+ (?:failed|passed|error))"
)


def summarise_errors(text: str, limit: int = 8) -> list[str]:
    """Return the most specific error lines, de-duplicated and in order.

    Section separators (``=== FAILURES ===``) and the underscored test headers
    score highly but say nothing, so they are excluded; what remains is the
    assertion text, the ``FAILED`` summary line and ``###[error]`` annotations.
    """
    out: list[str] = []
    for line in normalise_log(text).split("\n"):
        stripped = line.strip()
        if not stripped or _is_noise(stripped):
            continue
        if _SUMMARY_EXCLUDE.match(stripped) or _PYTEST_HEADER.match(stripped):
            continue
        if _score(stripped) < 8:
            continue
        # pytest prefixes the assertion detail with ``E`` and padding; drop it so the
        # line reads as a sentence in the report instead of as raw output.
        cleaned = _PYTEST_DETAIL.sub("", stripped)[:300]
        if cleaned not in out:
            out.append(cleaned)
        if len(out) >= limit:
            break
    return out
