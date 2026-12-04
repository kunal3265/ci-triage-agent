"""Apply a unified diff without shelling out to ``git`` or ``patch``.

The sandbox has to apply model-generated patches inside a throwaway workspace.
Shelling out to ``git apply`` needs a repository and lets a malformed diff do
unexpected things, so the subset of the format we accept is parsed and applied
here with exact context matching. Anything ambiguous raises
:class:`PatchConflict` instead of guessing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "FilePatch",
    "Hunk",
    "PatchConflict",
    "apply_unified_diff",
    "parse_unified_diff",
]


class PatchConflict(ValueError):
    """The diff does not apply cleanly to the target tree."""


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_length: int
    new_start: int
    new_length: int
    # (op, content) where op is one of " ", "+", "-"
    lines: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class FilePatch:
    old_path: str | None
    new_path: str | None
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def is_new(self) -> bool:
        return self.old_path is None

    @property
    def is_delete(self) -> bool:
        return self.new_path is None

    @property
    def path(self) -> str:
        target = self.new_path or self.old_path
        if target is None:  # pragma: no cover - parse rejects this
            raise PatchConflict("file patch has neither source nor destination")
        return target


def _clean_path(raw: str) -> str | None:
    """Normalise a diff header path; return None for ``/dev/null``."""
    value = raw.strip().split("\t")[0].strip()
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    if value in {"/dev/null", "dev/null"}:
        return None
    if value.startswith(("a/", "b/")):
        value = value[2:]
    return value


def parse_unified_diff(diff_text: str) -> list[FilePatch]:
    """Parse a unified diff into :class:`FilePatch` objects.

    Raises:
        PatchConflict: the text is not a unified diff we can apply.
    """
    if not diff_text or not diff_text.strip():
        raise PatchConflict("empty diff")

    raw_lines = diff_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    patches: list[FilePatch] = []

    old_path: str | None = None
    new_path: str | None = None
    hunks: list[Hunk] = []
    current: Hunk | None = None
    old_remaining = 0
    new_remaining = 0
    seen_header = False
    seen_old_header = False

    def flush() -> None:
        nonlocal old_path, new_path, hunks, current, old_remaining, new_remaining, seen_old_header
        if current is not None and (old_remaining or new_remaining):
            raise PatchConflict("truncated hunk: fewer lines than the header declares")
        if old_path is None and new_path is None:
            return
        if not hunks:
            raise PatchConflict(f"diff for {new_path or old_path} contains no hunks")
        patches.append(FilePatch(old_path=old_path, new_path=new_path, hunks=hunks))
        old_path = None
        new_path = None
        hunks = []
        current = None
        seen_old_header = False

    for line in raw_lines:
        if line.startswith("@@"):
            if old_path is None and new_path is None:
                raise PatchConflict("hunk before file header")
            match = _parse_hunk_header(line)
            if current is not None and (old_remaining or new_remaining):
                raise PatchConflict("truncated hunk: fewer lines than the header declares")
            current = match
            hunks.append(current)
            old_remaining = current.old_length
            new_remaining = current.new_length
            seen_header = True
            continue

        if line.startswith("--- "):
            flush()
            old_path = _clean_path(line[4:])
            seen_old_header = True
            continue

        if line.startswith("+++ "):
            if not seen_old_header and not patches:
                raise PatchConflict("destination header without a source header")
            new_path = _clean_path(line[4:])
            continue

        if line.startswith("diff --git"):
            flush()
            continue

        if current is None:
            # Metadata we deliberately ignore (index, modes, rename headers).
            if line.startswith(("index ", "new file mode", "deleted file mode", "old mode",
                                "new mode", "similarity index", "rename from", "rename to",
                                "GIT binary patch", "Binary files")):
                if line.startswith(("GIT binary patch", "Binary files")):
                    raise PatchConflict("binary diffs are not supported")
                continue
            if not line.strip():
                continue
            raise PatchConflict(f"unexpected line outside a hunk: {line[:80]!r}")

        op = line[:1]
        content = line[1:]
        if op == " ":
            current.lines.append((" ", content))
            old_remaining -= 1
            new_remaining -= 1
        elif op == "-":
            current.lines.append(("-", content))
            old_remaining -= 1
        elif op == "+":
            current.lines.append(("+", content))
            new_remaining -= 1
        elif op == "\\":
            continue  # "\ No newline at end of file"
        elif line == "":
            continue
        else:
            raise PatchConflict(f"malformed hunk line: {line[:80]!r}")

    flush()

    if not patches:
        raise PatchConflict("no file patches found")
    if not seen_header:
        raise PatchConflict("no hunks found")
    for patch in patches:
        if patch.old_path is None and patch.new_path is None:
            raise PatchConflict("empty file patch")
    return patches


def _parse_hunk_header(line: str) -> Hunk:
    # @@ -12,7 +12,9 @@ optional context
    header = line.split("@@")[1].strip() if line.count("@@") >= 2 else ""
    if not header:
        raise PatchConflict(f"malformed hunk header: {line[:80]!r}")
    parts = header.replace(",", " ").split()
    try:
        old_start = int(parts[0].lstrip("-"))
        old_length = int(parts[1]) if len(parts) > 1 else 1
        new_start = int(parts[2].lstrip("+"))
        new_length = int(parts[3]) if len(parts) > 3 else 1
    except (IndexError, ValueError) as exc:
        raise PatchConflict(f"malformed hunk header: {line[:80]!r}") from exc
    return Hunk(old_start, old_length, new_start, new_length, [])


def _resolve_target(root: Path, relative: str) -> Path:
    if Path(relative).is_absolute() or relative.startswith(("/", "\\")):
        raise PatchConflict(f"absolute paths are not allowed: {relative}")
    parts = Path(relative.replace("\\", "/")).parts
    if ".." in parts:
        raise PatchConflict(f"path traversal is not allowed: {relative}")
    target = (root / Path(*parts)).resolve()
    root_resolved = root.resolve()
    if root_resolved != target and root_resolved not in target.parents:
        raise PatchConflict(f"path escapes the workspace: {relative}")
    return target


def apply_unified_diff(diff_text: str, root: Path) -> list[str]:
    """Apply ``diff_text`` under ``root``; return the rewritten relative paths.

    Raises:
        PatchConflict: on any malformed hunk, context mismatch or unsafe path.
    """
    root = Path(root)
    if not root.is_dir():
        raise PatchConflict(f"workspace does not exist: {root}")

    patches = parse_unified_diff(diff_text)
    written: list[str] = []

    for patch in patches:
        target = _resolve_target(root, patch.path)

        if patch.is_delete:
            if target.exists():
                target.unlink()
            written.append(patch.path)
            continue

        original: list[str] = []
        if target.exists():
            original = target.read_text(encoding="utf-8").splitlines()

        result: list[str] = []
        cursor = 0
        for hunk in patch.hunks:
            start = hunk.old_start - 1 if hunk.old_start > 0 else 0
            if start < cursor:
                raise PatchConflict(f"overlapping hunks in {patch.path}")
            if start > len(original):
                raise PatchConflict(f"hunk starts past the end of {patch.path}")
            result.extend(original[cursor:start])

            position = start
            for op, content in hunk.lines:
                if op in {" ", "-"}:
                    if position >= len(original) or original[position] != content:
                        found = original[position] if position < len(original) else "<eof>"
                        raise PatchConflict(
                            f"context mismatch in {patch.path} near line {position + 1}: "
                            f"expected {content!r}, found {found!r}"
                        )
                    if op == " ":
                        result.append(content)
                    position += 1
                else:
                    result.append(content)
            cursor = position

        result.extend(original[cursor:])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(result) + ("\n" if result else ""), encoding="utf-8")
        written.append(patch.path)

    return written
