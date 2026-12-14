#!/usr/bin/env python3
"""Run every case in a dataset file through the CLI, one process per case.

The dataset workflow uses this so a single slow or broken case cannot stop the
others, and every case leaves a log next to its report:

    python evals/run_dataset.py --dataset evals/dataset/cases.json

Comments are never posted: these are other people's pull requests.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_cases(path: Path) -> list[dict]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = payload.get("cases", payload if isinstance(payload, list) else [])
    if not cases:
        raise SystemExit(f"error: no cases in {path}")
    return cases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a labelled dataset through the agent")
    parser.add_argument("--dataset", default=str(ROOT / "evals" / "dataset" / "cases.json"))
    parser.add_argument("--reports", default=str(ROOT / "reports"))
    parser.add_argument("--logs", default=str(ROOT / "eval-logs"))
    args = parser.parse_args(argv)

    cases = load_cases(Path(args.dataset))
    Path(args.reports).mkdir(parents=True, exist_ok=True)
    logs = Path(args.logs)
    logs.mkdir(parents=True, exist_ok=True)

    failed = 0
    for case in cases:
        repo = case["repo"]
        run_id = case["run_id"]
        name = f"{repo.replace('/', '__')}-{run_id}"
        command = [
            sys.executable,
            "main.py",
            "--repo", repo,
            "--run-id", str(run_id),
            "--no-comment",
            "--sandbox", "docker",
            "--log-level", "WARNING",
        ]
        start = time.monotonic()
        done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
        elapsed = time.monotonic() - start
        (logs / f"{name}.log").write_text(
            (done.stdout or "") + (done.stderr or ""), encoding="utf-8"
        )
        if done.returncode != 0:
            failed += 1
        print(f"{name} exit={done.returncode} {elapsed:.0f}s", flush=True)

    print(f"{len(cases)} case(s) run, {failed} with a non-zero exit")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
