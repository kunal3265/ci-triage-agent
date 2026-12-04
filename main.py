#!/usr/bin/env python3
"""Entry point: ``python main.py --repo owner/repo --run-id 12345``.

The package lives in ``src/`` so it can be installed, but the CLI also has to
work straight from a clone without an install step.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from ci_triage.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
