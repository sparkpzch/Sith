#!/usr/bin/env python3
"""Checkpoints for a project folder, like Claude Code's /rewind — in a shadow git repository.

The user's folder is never touched by this module except by `undo`: snapshots live in
runs/claude/snapshots/<folder-hash>.git (a separate GIT_DIR with the folder as work tree), so
it works the same for git repos (their own .git, index and history are left alone) and for
plain folders. The folder's .gitignore is honoured; dependency/cache folders are skipped.

    snapshot.py take <dir> [label]          → commit id (or nothing when the folder is too big)
    snapshot.py diff <dir> <before> <after> [--patch]
    snapshot.py undo <dir> <before> <after> restore what changed between the two snapshots,
                                            but never over edits made after <after> (conflicts)
Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORE = Path(os.environ.get("HFLOW_CLAUDE_STATE", ROOT / "runs" / "claude")) / "snapshots"
EXCLUDE = ["node_modules/", ".venv/", "venv/", "__pycache__/", "*.pyc", ".mypy_cache/", ".pytest_cache/",
           ".ruff_cache/", ".next/", ".nuxt/", ".gradle/", ".DS_Store", ".hermes-coder.lock"]
MAX_FILES = 20_000           # bigger folders are not snapshotted (undo then reports "unavailable")
TIMEOUT = 90


def git_dir(workdir: Path) -> Path:
    key = hashlib.sha1(str(workdir.resolve()).encode()).hexdigest()[:16]
    return STORE / f"{workdir.name[:40] or 'root'}-{key}.git"


def _git(workdir: Path, *args: str, binary: bool = False, check: bool = True):
    gd = git_dir(workdir)
    env = dict(os.environ, GIT_DIR=str(gd), GIT_WORK_TREE=str(workdir), GIT_INDEX_FILE=str(gd / "index"),
               GIT_AUTHOR_NAME="hermes", GIT_AUTHOR_EMAIL="hermes@localhost",
               GIT_COMMITTER_NAME="hermes", GIT_COMMITTER_EMAIL="hermes@localhost",
               GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    env.pop("GIT_CONFIG_GLOBAL", None)
    proc = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.quotepath=false",
                           "-c", "advice.addEmbeddedRepo=false", *args],
                          cwd=workdir, env=env, capture_output=True, timeout=TIMEOUT, text=not binary)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {(proc.stderr or b'')[-300:]}")
    return proc


def _init(workdir: Path) -> None:
    gd = git_dir(workdir)
    if (gd / "HEAD").exists():
        return
    gd.mkdir(parents=True, exist_ok=True)
    _git(workdir, "init", "-q")
    (gd / "info").mkdir(exist_ok=True)
    (gd / "info" / "exclude").write_text("\n".join(EXCLUDE) + "\n", encoding="utf-8")
    (gd / "description").write_text(f"snapshots of {workdir}\n", encoding="utf-8")


def take(workdir: Path, label: str = "") -> str:
    """Snapshot the folder; '' when it cannot (too many files, git missing, timeout)."""
    workdir = workdir.resolve()
    if workdir in (Path.home().resolve(), Path("/")):
        return ""
    try:
        _init(workdir)
        listed = _git(workdir, "ls-files", "--others", "--cached", "--exclude-standard", "-z").stdout
        if listed.count("\0") > MAX_FILES:
            return ""
        _git(workdir, "add", "-A", "--ignore-errors", check=False)
        tree = _git(workdir, "write-tree").stdout.strip()
        return _git(workdir, "commit-tree", tree, "-m", label or "snapshot").stdout.strip()
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return ""


def changes(workdir: Path, before: str, after: str) -> list[tuple[str, str]]:
    """[(A|M|D, path)] from snapshot `before` to `after`."""
    out = _git(workdir.resolve(), "diff", "--name-status", "--no-renames", "-z", before, after).stdout
    parts = [p for p in out.split("\0") if p]
    return [(parts[i][0], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]


def stat(workdir: Path, before: str, after: str) -> str:
    return _git(workdir.resolve(), "diff", "--stat=100", before, after).stdout.strip()


def patch(workdir: Path, before: str, after: str, limit: int = 60_000) -> str:
    text = _git(workdir.resolve(), "diff", "--no-color", "-U3", before, after).stdout
    return text if len(text) <= limit else text[:limit] + f"\n… (diff truncated at {limit} chars)\n"


def _blob_id(workdir: Path, rev: str, path: str) -> str:
    return _git(workdir, "rev-parse", f"{rev}:{path}", check=False).stdout.strip()


def _file_id(workdir: Path, path: str) -> str:
    full = workdir / path
    if not full.is_file():
        return ""
    return _git(workdir, "hash-object", "--", path, check=False).stdout.strip()


def _restore(workdir: Path, rev: str, path: str) -> None:
    data = _git(workdir, "cat-file", "blob", f"{rev}:{path}", binary=True).stdout
    mode = _git(workdir, "ls-tree", rev, "--", path).stdout.split(" ", 1)[0]
    full = workdir / path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_bytes(data)
    full.chmod(0o755 if mode == "100755" else 0o644)


def undo(workdir: Path, before: str, after: str) -> dict:
    """Put back what changed between `before` and `after`. A file edited again since `after` (by the
    user or a later run) is left alone and listed as a conflict — undo never destroys newer work."""
    workdir = workdir.resolve()
    done: dict[str, list[str]] = {"restored": [], "removed": [], "conflicts": []}
    for status, path in changes(workdir, before, after):
        now, then = _file_id(workdir, path), _blob_id(workdir, after, path) if status != "D" else ""
        if status == "A":                       # created by the run
            if not now:
                continue
            if now == then:
                (workdir / path).unlink()
                done["removed"].append(path)
            else:
                done["conflicts"].append(path)
        elif status == "M":
            if now == then:
                _restore(workdir, before, path)
                done["restored"].append(path)
            else:
                done["conflicts"].append(path)
        elif status == "D":                     # deleted by the run
            if now:
                done["conflicts"].append(path)
            else:
                _restore(workdir, before, path)
                done["restored"].append(path)
    for path in done["removed"]:                # drop folders the run created and left empty
        parent = (workdir / path).parent
        while parent != workdir and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    return done


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "take":
        print(take(Path(argv[1]), argv[2] if len(argv) > 2 else ""))
        return 0
    if len(argv) >= 4 and argv[0] in ("diff", "undo"):
        w = Path(argv[1])
        if argv[0] == "undo":
            print(json.dumps(undo(w, argv[2], argv[3]), indent=1))
        elif "--patch" in argv:
            print(patch(w, argv[2], argv[3]))
        else:
            print(stat(w, argv[2], argv[3]))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
