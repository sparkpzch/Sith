#!/usr/bin/env python3
"""Compatibility entry point: claude_run.py = code_run.py (the coding harness), Claude Code by default.

Everything — engines, checks, snapshots/undo, review, sessions — lives in code_run.py; see its help.
Old commands keep working: `claude_run.py --workdir DIR --model sonnet --check … <<'BRIEF' … BRIEF`.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import code_run  # noqa: E402

if __name__ == "__main__":
    sys.exit(code_run.main())
