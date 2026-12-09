#!/usr/bin/env python3
"""code_run — Sith's coding harness: one workflow, any coding engine / model.

Sith is the manager; an engine (Claude Code, Hermes coder, Codex) is the engineer. Like Claude Code
or Codex themselves, a task goes explore → (plan) → edit → test → review → report, but the parts
that must not depend on the model's honesty are done here, by code:

  0 preflight   engine logged in / provider answering / key present — before anything is spent;
                down → the first working engine of CODE_FALLBACK (models.env), else PROVIDER_DOWN
                with the engines that work right now
  1 snapshot    the folder is checkpointed (shadow git, outside the project) → `--undo` any run
  2 baseline    the project's own tests are run before the change (regression guard)
  3 engine      runs with a tool allowlist / sandbox, continues the folder's last session
                (`--new` = fresh); `--plan` = read-only planning run (files changed → reverted)
  4 checks      the --check commands are locked for the task and run here, sandboxed
  5 regression  tests that passed before and fail now → FAIL
  6 review      on PASS: a different model reviews the diff read-only (CODE_REVIEWER); blocker /
                major findings → REVIEW_CHANGES, fixed in the next run (not on the last run)
  7 verdict     JSON for Sith, rounds capped (3 per task), same failure twice → stop

    code_run.py --workdir DIR --model sonnet --check "python3 -m pytest -q" <<'BRIEF'
    <task brief>
    BRIEF
    --model: claude:<haiku|sonnet|opus> (or just sonnet) · hermes:<PRESET> (or just LOCAL) ·
             codex:<PRESET> · local / api (= CODE_LOCAL / CODE_API in config/models.env)
    code_run.py --engines                      what can run right now, and what it costs
    code_run.py --plan --workdir DIR --model opus <<'BRIEF' … BRIEF      plan only, no edits
    code_run.py --diff [N|folder]              what the last run changed
    code_run.py --undo [N|folder]              put the files back as they were before the last run

Projects (like `claude --resume`): `--sessions` lists every project folder an engine or the Flow team
worked on (● = running now; `--open` = in a Terminal window, for Sith), `--show [N|folder]` shows one,
`--resume N|folder|id` continues it. Switching engine on a folder keeps its locked checks and round
count (the new engine starts its own session). Stop: `--cancel [N|folder]` → CANCELLED (not counted).

Progress: the engine's steps stream to runs/claude/live.log; from a non-terminal (Sith) a Terminal
window follows it (`--no-watch` / HFLOW_NO_WATCH=1 = off).

Prints one JSON object. verdict: PASS | FAIL | REVIEW_CHANGES | UNVERIFIED (no checks) | PLAN_READY |
LIMIT | NOT_LOGGED_IN | PROVIDER_DOWN | PROVIDER_ERROR | ENGINE_UNSUPPORTED | BUSY | ERROR |
STOP_ROUNDS | STOP_NO_PROGRESS | CANCELLED | DRY_RUN. Exit 0 only for PASS
(and PLAN_READY / DRY_RUN).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import shlex
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engines  # noqa: E402
import flow_gate  # noqa: E402
import snapshot  # noqa: E402
import pstack_workflow  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = Path(os.environ.get("HFLOW_CLAUDE_STATE", ROOT / "runs" / "claude"))
MAX_RUNS = 3  # first run + 2 follow-ups per task (runs since the session's last PASS)
BASE_TOOLS = ["Read", "Edit", "Write", "Glob", "Grep", "Bash(git status*)", "Bash(git diff*)",
              "Bash(python3 *)", "Bash(npm test*)", "Bash(npm run *)", "Bash(node --check *)"]
EXTRA_TOOL = re.compile(r"^Bash\([\w .:/*=-]+\)$")
LIMIT_RE = re.compile(r"usage limit|rate.?limit|limit reached|limit will reset|resets at|out of (extra )?usage",
                      re.I)
LOGIN_RE = re.compile(r"not logged in|please run /login|invalid api key", re.I)
UNTESTED_RE = re.compile(r"untested|not tested|haven'?t (run|tested)|didn'?t (run|test)|could(n'?t| not) "
                         r"(run|test|verify)|was blocked|ยังไม่ได้ทดสอบ", re.I)
# A check must be able to fail. These pass no matter what the work looks like…
ALWAYS_PASS = re.compile(r"\|\|\s*(true|:|exit\s+0|echo\b[^|;&]*)\s*\)?\s*$|;\s*(true|exit\s+0)\s*$")
TRIVIAL = {"pwd", "true", ":", "echo", "printf", "find", "tree", "date", "whoami"}


def trivial(part: str) -> bool:
    """A command that exits 0 whatever the files are: echo/find/…, or `ls` of nothing but the folder."""
    words = part.split()
    if words[0] == "ls":
        return all(w.startswith("-") or w.rstrip("/") in (".", "") for w in words[1:])
    return words[0] in TRIVIAL
# …and these never exit, so they always hit the timeout.
NEVER_ENDS = re.compile(r"http\.server|\bnpm\s+(run\s+)?(dev|start|serve)\b|\b(yarn|pnpm)\s+(dev|start)\b|"
                        r"\bnpx\s+(serve|vite|live-server|http-server)\b|^\s*(serve|vite|live-server|"
                        r"http-server|nodemon)\b|\btail\s+-f\b|\bwatch\b|--watch\b|runserver", re.I)


def fail(msg: str, code: int = 2) -> int:
    print(json.dumps({"verdict": "ERROR", "error": msg}, ensure_ascii=False))
    return code


def extra_tools(items: list[str]) -> list[str]:
    out = []
    for item in items:
        if not EXTRA_TOOL.match(item) or flow_gate.denied(item[5:-1]) or re.search(r"\brm\b", item):
            raise ValueError(f"tool pattern not allowed: {item!r} (ask the user first)")
        out.append(item)
    return out


SHELL_BUILTINS = {"test", "[", "[[", "!", "cd", "true", "false", "echo", "printf", "(", "{"}


def bad_check(cmd: str, workdir: Path) -> str:
    """Why a --check cannot work as a command (checked before spending Claude quota), or ''."""
    if subprocess.run(["/bin/bash", "-n", "-c", cmd], capture_output=True).returncode != 0:
        return "shell syntax error"
    if ALWAYS_PASS.search(cmd.strip()):
        return "ends in `|| true` / `; true` style, so it passes even when the work is broken"
    defects = flow_gate.lint(cmd)        # same rules as the Flow team's locked checks
    if defects:
        return defects[0]
    if NEVER_ENDS.search(cmd):
        return "starts a server or watcher that never exits — check the files instead (e.g. `node --check app.js`)"
    if all(trivial(part) for part in re.split(r"&&|\|\||;|\|", cmd) if part.split()):
        return "only lists or prints things, so it passes whatever the work is (use `test -s`, `grep -q`, a test run)"
    first = cmd.strip().split()[0] if cmd.strip() else ""
    if "=" in first and not first.startswith(("./", "/")):   # VAR=value cmd
        rest = cmd.strip().split()[1:]
        first = rest[0] if rest else ""
    if not first or first in SHELL_BUILTINS or shutil.which(first):
        return ""
    target = Path(first).expanduser()
    if (workdir / target).exists() or target.exists():
        return ""
    return f"'{first}' is not a command or file — a check must be a runnable command (exit 0 = pass)"


def load_state(session: str) -> dict:
    path = STATE_DIR / f"{session}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}




def claude_logged_in() -> bool | None:
    """False only when `claude auth status` clearly says so; None when it cannot tell."""
    try:
        proc = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True, timeout=20)
        return bool(json.loads(proc.stdout).get("loggedIn"))
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return None


def last_session(workdir: Path) -> str:
    """The most recent claude_run session for this folder, or ''."""
    if not STATE_DIR.is_dir():
        return ""
    found = []
    for path in STATE_DIR.glob("*.json"):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if state.get("workdir") == str(workdir) and state.get("runs"):
            found.append((state["runs"][-1].get("at", ""), path.stat().st_mtime, path.stem))
    return max(found)[2] if found else ""


NON_ATTEMPT_VERDICTS = {"PLAN_READY", "CANCELLED", "ERROR", "PROVIDER_ERROR", "PROVIDER_DOWN",
                        "LIMIT", "NOT_LOGGED_IN", "ENGINE_UNSUPPORTED", "BUSY", "DRY_RUN"}


def task_runs(runs: list[dict]) -> int:
    """Runs since the last PASS — the round cap is per task, not per session. Planning runs,
    cancelled runs and pre-execution/provider errors do not count."""
    n = 0
    for run in reversed(runs):
        if run.get("verdict") == "PASS":
            break
        if run.get("verdict") not in NON_ATTEMPT_VERDICTS:
            n += 1
    return n


def save_state(session: str, state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / f"{session}.json").write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n",
                                               encoding="utf-8")


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"   # same look as `hflow --watch`


def short(text: str, n: int = 140) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


def headline(brief: str) -> str:
    """A brief's first line, for session lists."""
    lines = brief.strip().splitlines()
    return short(lines[0].lstrip("# "), 120) if lines else ""


def fmt_secs(secs: float) -> str:
    secs = int(max(secs, 0))
    return f"{secs // 3600}h {secs % 3600 // 60:02d}m" if secs >= 3600 else \
        f"{secs // 60}m {secs % 60:02d}s" if secs >= 60 else f"{secs}s"


def event_ts(event: dict) -> float:
    if isinstance(event.get("_ts"), (int, float)):
        return float(event["_ts"])
    try:   # Claude Code transcripts carry ISO timestamps
        return datetime.fromisoformat(str(event["timestamp"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return time.time()


def tool_label(part: dict, workdir: str = "") -> str:
    """tool_use block → 'Write index.html' or 'Bash python3 -m pytest'."""
    inp = part.get("input") or {}
    name = str(part.get("name", "?")).split("__")[-1]
    what = inp.get("file_path") or inp.get("command") or inp.get("pattern") or inp.get("description") or ""
    if workdir and isinstance(what, str) and what.startswith(workdir.rstrip("/") + "/"):
        what = what[len(workdir.rstrip("/")) + 1:]
    return f"{name} {short(what, 90)}".strip()


class Renderer:
    """`hflow --watch` style: a permanent line per finished step, one live line redrawn in place
    (spinner, current step, elapsed, turn). Non-terminal output (a log) gets the permanent lines only."""

    def __init__(self, out, tty: bool, max_turns: int | None = None):
        self.out, self.tty, self.max_turns = out, tty, max_turns
        self.lock = threading.Lock()
        self.pending: dict[str, tuple[str, float]] = {}   # tool_use_id -> (label, started); parallel calls
        self.turns: set[str] = set()
        self.began: float | None = None
        self.workdir = ""
        self.drawn = self.done = self.mute = False
        self.n = 0
        self.name = "Claude"

    def _line(self, text: str) -> None:
        if self.mute:
            return
        if self.tty and self.drawn:
            self.out.write("\r\033[K")
            self.drawn = False
        self.out.write(text + "\n")
        self.out.flush()

    def _close(self, ok: bool, ts: float, tool_id: str | None = None) -> None:
        """Finish one tool call (its result arrived) or, with no id, every call still open."""
        for tid in ([tool_id] if tool_id else list(self.pending)):
            if tid in self.pending:
                label, t0 = self.pending.pop(tid)
                self._line(f"  {time.strftime('%H:%M:%S', time.localtime(t0))}  {'✓' if ok else '✗'} {label}"
                           f"  ({fmt_secs(ts - t0)})")

    def feed(self, event: dict) -> None:
        with self.lock:
            self._feed(event)
            self._draw()

    def tick(self) -> None:
        with self.lock:
            self.n += 1
            self._draw()

    def _feed(self, e: dict) -> None:
        ts, kind = event_ts(e), e.get("type")
        self.began = self.began or ts
        self.workdir = self.workdir or str(e.get("cwd") or "")   # transcripts carry cwd
        at = f"  {time.strftime('%H:%M:%S', time.localtime(ts))}  "
        if kind == "wrapper":
            if e.get("kind") == "start":
                self.max_turns, self.workdir = e.get("max_turns") or self.max_turns, e.get("workdir", "")
                self.name = str(e.get("label") or f"Claude Code ({e.get('model', '?')})").split(" (")[0]
                self._line(f"{e.get('label') or 'Claude Code (' + str(e.get('model', '?')) + ')'} · "
                           f"{Path(self.workdir).name or self.workdir}")
                if e.get("brief"):
                    self._line(f"  brief: {short(e['brief'], 110)}")
                self._line("")
            elif e.get("kind") == "line":
                self._line(at + e.get("text", ""))
            elif e.get("kind") == "end":
                self._close(True, ts)
                total = f"  ({fmt_secs(ts - self.began)})" if self.began else ""
                self._line(f"\n■ verdict: {e.get('verdict', '?')}{total}")
                self.done = True
            return
        if kind == "system" and e.get("subtype") == "init":
            self._line(at + f"▶ session {str(e.get('session_id', '?'))[:8]} · {e.get('model', '?')}")
            return
        if kind == "result":
            self._close(not e.get("is_error"), ts)
            self._line(at + f"■ {self.name} จบ ({e.get('num_turns', len(self.turns))} turns) → รัน checks…")
            return
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        if kind == "assistant" and msg.get("id"):
            self.turns.add(msg["id"])
        content = msg.get("content")
        if not isinstance(content, list):
            return
        for part in content:
            if not isinstance(part, dict):
                continue
            if kind == "assistant" and part.get("type") == "text" and part.get("text", "").strip():
                self._line(at + "💬 " + short(part["text"], 110))
            elif kind == "assistant" and part.get("type") == "tool_use":
                self.pending[part.get("id") or f"t{len(self.pending)}"] = (tool_label(part, self.workdir), ts)
            elif kind == "user" and part.get("type") == "tool_result" and part.get("tool_use_id") in self.pending:
                self._close(not part.get("is_error"), ts, part["tool_use_id"])
                if part.get("is_error"):
                    body = part.get("content")
                    if isinstance(body, list):
                        body = " ".join(c.get("text", "") for c in body if isinstance(c, dict))
                    self._line(f"  {'':8}    ⚠ {short(body or 'tool error', 100)}")

    def _draw(self) -> None:
        if not self.tty or self.done or self.mute:
            return
        now = time.time()
        turn = f"turn {len(self.turns)}" + (f"/{self.max_turns}" if self.max_turns else "")
        if self.pending:
            label, t0 = next(iter(self.pending.values()))
            more = f" +{len(self.pending) - 1}" if len(self.pending) > 1 else ""
            text = f"  {SPINNER[self.n % len(SPINNER)]} {label}{more}   ({fmt_secs(now - t0)} · {turn})"
        else:
            text = f"  {SPINNER[self.n % len(SPINNER)]} กำลังคิด…   ({fmt_secs(now - (self.began or now))} · {turn})"
        width = max(40, shutil.get_terminal_size((100, 20)).columns - 1)
        self.out.write("\r\033[K" + text[:width])
        self.out.flush()
        self.drawn = True


class Progress:
    """Live progress of one run: raw events → runs/claude/live.jsonl (what the window follows),
    readable lines → live.log; stderr when a person runs this in a terminal, else a Terminal window."""

    def __init__(self, live: Path, start: dict, watch: bool):
        live.parent.mkdir(parents=True, exist_ok=True)
        self.jsonl, self.log = live.with_suffix(".jsonl"), live.with_suffix(".log")
        self.jsonl.write_text("", encoding="utf-8")
        self.logfh = self.log.open("w", encoding="utf-8")
        for latest, target in ((STATE_DIR / "live.jsonl", self.jsonl), (STATE_DIR / "live.log", self.log)):
            if latest != target:      # runs/claude/live.log = the newest run (parallel runs each keep their own)
                latest.unlink(missing_ok=True)
                try:
                    latest.symlink_to(target)
                except OSError:
                    pass
        self.views = [Renderer(self.logfh, tty=False)]
        if sys.stderr.isatty():
            self.views.append(Renderer(sys.stderr, tty=True))
            self._ticker = threading.Thread(target=self._spin, daemon=True)
            self._ticker.start()
        self.marker = RUNNING_DIR / f"{os.getpid()}.json"
        self.info = {"pid": os.getpid(), "session": start.get("session", ""), "workdir": start.get("workdir"),
                     "model": start.get("model"), "engine": start.get("engine", "claude"),
                     "label": start.get("label", ""), "brief": headline(start.get("brief", "")),
                     "live": str(self.jsonl), "started": time.time()}
        RUNNING_DIR.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(json.dumps(self.info, ensure_ascii=False), encoding="utf-8")
        self.window = False
        if watch and not sys.stderr.isatty() and sys.platform == "darwin" and shutil.which("open"):
            self.window = open_watch_window(self.jsonl, os.getpid())
        self.event(dict(start, type="wrapper", kind="start"))

    def _spin(self) -> None:
        while not self.views[-1].done:
            time.sleep(0.15)
            self.views[-1].tick()

    def event(self, event: dict) -> None:
        if event.get("type") == "system" and event.get("session_id") and not self.info["session"]:
            self.info["session"] = event["session_id"]      # now --sessions can name it
            self.marker.write_text(json.dumps(self.info, ensure_ascii=False), encoding="utf-8")
        event = dict(event, _ts=time.time())
        with self.jsonl.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        for view in self.views:
            view.feed(event)

    def say(self, text: str) -> None:
        self.event({"type": "wrapper", "kind": "line", "text": text})

    def end(self, verdict: str, keep_in: Path | None = None) -> None:
        self.event({"type": "wrapper", "kind": "end", "verdict": verdict})
        self.logfh.close()
        self.marker.unlink(missing_ok=True)
        if keep_in:   # each run keeps its own steps for --show
            keep_in.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.jsonl, keep_in / "live.jsonl")
            shutil.copyfile(self.log, keep_in / "live.log")
        if self.jsonl.parent.name == "live":     # per-run copies are kept in the run folder above
            for old in sorted(self.jsonl.parent.glob("*.jsonl"), key=lambda f: f.stat().st_mtime)[:-20]:
                old.unlink(missing_ok=True)
                old.with_suffix(".log").unlink(missing_ok=True)


def open_window(title: str, script: Path, *argv: str) -> bool:
    """Open a Terminal window on this Mac running `code_run.py <argv>` (from Sith, which has no terminal)."""
    if sys.platform != "darwin" or not shutil.which("open"):
        return False
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(f"#!/bin/zsh\nclear\nprintf '\\e]0;{title}\\a'\n"
                      f"exec {shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} "
                      + " ".join(shlex.quote(a) for a in argv) + "\n", encoding="utf-8")
    script.chmod(0o755)
    return subprocess.run(["open", "-a", "Terminal", str(script)], capture_output=True).returncode == 0


def open_watch_window(source: Path, pid: int) -> bool:
    """The live view of the run in progress."""
    return open_window("Coding — live", source.with_suffix(".command"), "--watch", str(source), "--pid", str(pid))


def watch(source: Path, pid: int | None, backlog: int = 40, follow: bool = True) -> int:
    """Follow a live.jsonl (or a Claude Code session transcript) until the run ends or `pid` exits;
    follow=False shows what is recorded and returns."""
    view = Renderer(sys.stdout, sys.stdout.isatty())
    running = (lambda: True) if not pid else (lambda: alive(pid))
    while not source.exists():
        if not running() or not follow:
            print(f"ไม่พบ {source}")
            return 1
        time.sleep(0.5)
    with source.open(encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()
        partial = "" if not lines or lines[-1].endswith("\n") else lines.pop()
        view.mute = True                         # long transcripts: only the last steps are shown
        for i, raw in enumerate(lines):
            view.mute = i < len(lines) - backlog
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict):
                view.feed(event)
        view.mute = False
        last_check = 0.0
        while follow and not view.done:
            chunk = fh.readline()
            if chunk:
                partial += chunk
                if not partial.endswith("\n"):
                    continue
                raw, partial = partial, ""
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    view.feed(event)
                continue
            view.tick()
            time.sleep(0.15)
            if time.monotonic() - last_check > 2:
                last_check = time.monotonic()
                if not running():
                    break
    if view.tty and view.drawn:
        sys.stdout.write("\r\033[K")
    if follow:
        print("\n(จบแล้ว — ปิดหน้าต่างนี้ได้ ผลลัพธ์ไปขึ้นที่ Sith)")
    elif view.pending:
        print(f"  … ค้างอยู่ที่: {', '.join(label for label, _ in view.pending.values())}")
    return 0


RUNNING_DIR = STATE_DIR / "running"
PROJECTS = Path.home() / ".claude" / "projects"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop_group(pid: int, grace: float = 5.0) -> None:
    """SIGTERM the process group led by pid (claude + MCP servers it started), SIGKILL after grace."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        deadline = time.time() + grace
        while time.time() < deadline:
            try:
                os.killpg(pid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.2)


def cancel_runs(ref: str) -> int:
    """--cancel: stop the run(s) in progress — all, or the one whose folder / row number matches ref."""
    runs = running_now()
    if ref:
        rows = all_projects()
        proj = find_project(ref, rows)
        folder = (proj or {}).get("workdir", "")
        runs = [r for r in runs if folder and r.get("workdir") == folder
                or ref.lower() in Path(r.get("workdir", "")).name.lower()]
    if not runs:
        print(json.dumps({"verdict": "NOTHING_RUNNING", "message": "no coding run in progress"
                          + (f" for {ref!r}" if ref else "")}, ensure_ascii=False))
        return 0
    stopped = []
    for info in runs:
        pid = int(info["pid"])
        (RUNNING_DIR / f"{pid}.cancel").write_text(str(time.time()), encoding="utf-8")
        child = int(info.get("child") or 0)
        if not child:    # runs started before `child` was recorded: claude is a direct child
            kids = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
            child = int(kids[0]) if kids else 0
        if child:
            try:
                os.kill(child, signal.SIGTERM)
            except ProcessLookupError:
                pass
            stop_group(child)
        deadline = time.time() + 20
        while alive(pid) and time.time() < deadline:   # the wrapper writes its CANCELLED report
            time.sleep(0.3)
        stopped.append({"pid": pid, "model": info.get("model"), "workdir": info.get("workdir"),
                        "brief": info.get("brief"), "stopped": not alive(pid)})
    print(json.dumps({"verdict": "CANCELLED", "runs": stopped,
                      "next": "to switch model: run the same code_run.py command again with the new "
                              "--model (same --workdir, --check and brief); it continues the folder's task"},
                     ensure_ascii=False, indent=1))
    return 0 if all(r["stopped"] for r in stopped) else 1


def running_now() -> list[dict]:
    """claude_run.py processes working right now (stale markers from crashed runs are removed)."""
    out = []
    for path in RUNNING_DIR.glob("*.json") if RUNNING_DIR.is_dir() else []:
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            info = {}
        if info.get("pid") and alive(int(info["pid"])):
            out.append(info)
        else:
            path.unlink(missing_ok=True)
    return out


def all_sessions() -> list[dict]:
    """Every session, newest activity first; running ones first of all."""
    rows: dict[str, dict] = {}
    for path in STATE_DIR.glob("*.json") if STATE_DIR.is_dir() else []:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if not isinstance(state, dict) or "runs" not in state:
            continue
        last = state["runs"][-1] if state["runs"] else {}
        rows[path.stem] = {"session": path.stem, "workdir": state.get("workdir", ""), "runs": state["runs"],
                           "checks": state.get("checks", []), "last": last, "at": last.get("at", ""),
                           "running": None}
    for info in running_now():
        sid = info.get("session") or f"(new) pid {info['pid']}"
        row = rows.setdefault(sid, {"session": sid, "workdir": info.get("workdir", ""), "runs": [], "checks": [],
                                    "last": {}, "at": ""})
        row["running"] = info
        row["at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(info.get("started", time.time())))
    return sorted(rows.values(), key=lambda r: (r["running"] is not None, r["at"]), reverse=True)


def find_session(ref: str | None, rows: list[dict] | None = None) -> dict | None:
    """'' / None = latest · '3' = row 3 of --sessions · id or id prefix · folder path or folder name."""
    rows = all_sessions() if rows is None else rows
    if not rows:
        return None
    ref = (ref or "").strip()
    if not ref:
        return rows[0]
    if ref.isdigit() and 1 <= int(ref) <= len(rows) and len(ref) < 4:
        return rows[int(ref) - 1]
    hits = [r for r in rows if r["session"].startswith(ref)]
    if not hits:
        want = str(Path(ref).expanduser().resolve()) if "/" in ref or ref.startswith("~") else ref
        hits = [r for r in rows if r["workdir"] == want or Path(r["workdir"]).name.lower() == ref.lower()]
    return hits[0] if hits else None


def transcript(session: str, workdir: str) -> Path | None:
    """Claude Code's own record of the session (has every step, also for runs from before live logs)."""
    path = PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", workdir) / f"{session}.jsonl"
    if path.exists():
        return path
    return next(iter(PROJECTS.glob(f"*/{session}.jsonl")), None) if PROJECTS.is_dir() else None


def first_task(session: str, workdir: str) -> str:
    """The session's first brief, from Claude's transcript (sessions from before briefs were recorded)."""
    path = transcript(session, workdir)
    if not path:
        return ""
    with path.open(encoding="utf-8", errors="replace") as fh:
        for _, raw in zip(range(200), fh):
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            content = (event.get("message") or {}).get("content") if event.get("type") == "user" else None
            if isinstance(content, list):
                content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
            if isinstance(content, str) and content.strip():
                return content.strip().splitlines()[0].lstrip("# ")
    return ""


HERMES_RUNS = Path(os.environ.get("HFLOW_RUNS_DIR", ROOT / "runs"))
PATH_RE = re.compile(r"(?:~|/Users|/Volumes)/\S[^`'\"<>|\n]*")


def ago(at: str) -> str:
    try:
        secs = time.time() - time.mktime(time.strptime(at, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return at or "?"
    return "เมื่อกี้" if secs < 60 else f"{fmt_secs(secs).split()[0]} ที่แล้ว" if secs < 86400 else at[5:16]


def project_of(text: str) -> str:
    """The folder a Flow request works in, outside this repo (eval runs live inside it).
    Paths may contain spaces: the longest prefix that exists wins; a folder deleted since then still
    counts (its path up to the first space)."""
    for m in PATH_RE.finditer(text):
        words = m.group(0).rstrip(" .,:;)").split(" ")
        found = next((Path(" ".join(words[:n]).rstrip(" .,:;)")).expanduser() for n in range(len(words), 0, -1)
                      if Path(" ".join(words[:n]).rstrip(" .,:;)")).expanduser().exists()), None)
        path = found or Path(words[0].rstrip(" .,:;)")).expanduser()
        folder = (path if path.is_dir() or (not found and not path.suffix) else path.parent).resolve()
        if folder != ROOT and ROOT not in folder.parents:
            return str(folder)
    return ""


def flow_runs() -> list[dict]:
    """Sith Flow runs that worked on a real project folder (eval runs inside this repo are left out)."""
    out = []
    for run_dir in sorted(HERMES_RUNS.glob("2*-*")) if HERMES_RUNS.is_dir() else []:
        req = run_dir / "REQUEST.md"
        try:
            text = req.read_text(encoding="utf-8")
            run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        folder = project_of(text)
        if not folder:
            continue
        gate = run.get("gate") if isinstance(run.get("gate"), dict) else {}
        report = run_dir / "REPORT.md"
        if report.exists():
            status = gate.get("verdict") or "done"
            at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(report.stat().st_mtime))
        else:
            status = ("⛔ " + gate["stopped"]) if gate.get("stopped") else "ยังไม่จบ (hflow --status)"
            at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime((run_dir / "run.json").stat().st_mtime))
        out.append({"kind": "flow", "workdir": folder, "run_dir": str(run_dir), "at": at, "status": status,
                    "task": headline(text), "report": str(report) if report.exists() else ""})
    return out


def all_projects() -> list[dict]:
    """One row per project folder: every Claude session and Flow run that worked on it, newest first."""
    items = []
    for row in all_sessions():
        for i, r in enumerate(row["runs"], 1):
            items.append({"kind": "claude", "workdir": row["workdir"], "session": row["session"], "run": i,
                          "at": r.get("at", ""), "status": r.get("verdict", "?"), "model": r.get("model", ""),
                          "engine": r.get("engine") or f"claude:{r.get('model', '')}",
                          "cost": r.get("cost") or 0, "task": r.get("brief", ""), "failing": r.get("failing", [])})
        if row["running"]:
            info = row["running"]
            items.append({"kind": "claude", "workdir": row["workdir"], "session": row["session"],
                          "run": len(row["runs"]) + 1, "at": row["at"], "status": "● กำลังทำ", "running": info,
                          "model": info.get("model", ""), "engine": info.get("engine") or "claude", "cost": 0, "task": info.get("brief", ""), "failing": []})
    items += flow_runs()
    projects: dict[str, dict] = {}
    for it in sorted(items, key=lambda x: x["at"]):
        proj = projects.setdefault(it["workdir"], {"workdir": it["workdir"], "name": Path(it["workdir"]).name,
                                                   "items": [], "checks": [], "sessions": []})
        proj["items"].append(it)
        if it["kind"] == "claude" and it["session"] not in proj["sessions"]:
            proj["sessions"].append(it["session"])
    for proj in projects.values():
        last = proj["items"][-1]
        proj["last"], proj["at"] = last, last["at"]
        proj["running"] = next((it["running"] for it in proj["items"] if it.get("running")), None)
        for it in reversed(proj["items"]):        # the task: latest brief we know
            if it["kind"] == "claude" and not it["task"]:
                it["task"] = first_task(it["session"], it["workdir"])
            if it["task"]:
                proj["task"] = it["task"]
                break
        proj.setdefault("task", "")
        proj["cost"] = sum(it.get("cost") or 0 for it in proj["items"])
        state = load_state(proj["sessions"][-1]) if proj["sessions"] and not proj["sessions"][-1].startswith("(") else {}
        proj["checks"] = state.get("checks", [])
    return sorted(projects.values(), key=lambda pr: (pr["running"] is not None, pr["at"]), reverse=True)


def find_project(ref: str | None, rows: list[dict] | None = None) -> dict | None:
    """'' = latest · '2' = row 2 of the list · folder name / path · a Claude session id (prefix)."""
    rows = all_projects() if rows is None else rows
    if not rows:
        return None
    ref = (ref or "").strip()
    if not ref:
        return rows[0]
    if ref.isdigit() and len(ref) < 4 and 1 <= int(ref) <= len(rows):
        return rows[int(ref) - 1]
    want = str(Path(ref).expanduser().resolve()) if "/" in ref or ref.startswith("~") else ""
    for test in (lambda pr: pr["workdir"] == want, lambda pr: pr["name"].lower() == ref.lower(),
                 lambda pr: any(sid.startswith(ref) for sid in pr["sessions"]),
                 lambda pr: ref.lower() in pr["name"].lower()):
        hits = [pr for pr in rows if test(pr)]
        if hits:
            return hits[0]
    return None


def engine_name(spec: str) -> str:
    kind = (spec or "claude").split(":")[0]
    return {"claude": "Claude", "hermes": "Hermes", "codex": "Codex"}.get(kind, kind)


def mark(status: str) -> str:
    return status if status.startswith(("●", "⛔")) else ("✓ " if status == "PASS" else "✗ " if status in
                                                          ("FAIL", "ERROR", "STOP_ROUNDS", "STOP_NO_PROGRESS",
                                                           "LIMIT", "REVIEW_CHANGES", "PROVIDER_ERROR") else "· ") + status


def list_sessions() -> int:
    rows = all_projects()
    if not rows:
        print("ยังไม่มีโปรเจกต์ที่ Sith ส่งให้ Claude Code / ทีม Flow ทำ")
        return 1
    print(f"  {'#':>2}  {'โปรเจกต์':<24} {'ล่าสุด':<10} {'สถานะ':<18} {'ทำโดย':<17} {'cost':>6}  งานล่าสุด")
    for i, pr in enumerate(rows, 1):
        kinds: dict[str, int] = {}
        for it in pr["items"]:
            name = "Flow" if it["kind"] == "flow" else engine_name(it.get("engine", "claude"))
            kinds[name] = kinds.get(name, 0) + 1
        who = ", ".join(f"{k} ×{n}" for k, n in kinds.items())
        status = mark(pr["last"]["status"])
        if pr["running"]:
            status = f"● กำลังทำ {fmt_secs(time.time() - pr['running'].get('started', time.time()))}"
        name = pr["name"] + ("" if Path(pr["workdir"]).exists() else " (ลบแล้ว)")
        print(f"  {i:>2}  {short(name, 24):<24} {ago(pr['at']):<10} {short(status, 18):<18} {who:<17} "
              f"{('$%.2f' % pr['cost']) if pr['cost'] else '—':>6}  {short(pr['task'], 44)}")
    if sys.stdin.isatty() and sys.stdout.isatty():
        try:
            pick = input("\nพิมพ์หมายเลขโปรเจกต์เพื่อดู (Enter = ออก): ").strip()
            if not pick or pick.lower() == "q":
                return 0
            print()
            show_session(pick, rows)
            again = input("\nEnter = กลับไปรายการ · q = ออก: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if again != "q":
            print("\033[2J\033[H", end="")
            return list_sessions()
    else:
        print("\nดูโปรเจกต์: code_run.py --show <# หรือชื่อโฟลเดอร์>  ·  ต่องาน: --resume <#>  ·  ย้อนการแก้: --undo <#>")
    return 0


def show_session(ref: str | None, rows: list[dict] | None = None) -> int:
    pr = find_project(ref, rows)
    if not pr:
        print(f"ไม่พบโปรเจกต์ {ref!r} — ดูรายการด้วย claude_run.py --sessions")
        return 1
    gone = "" if Path(pr["workdir"]).exists() else "  (โฟลเดอร์นี้ไม่มีแล้ว — ถูกย้ายหรือลบ)"
    print(f"โปรเจกต์ {pr['name']}\n  โฟลเดอร์  {pr['workdir']}{gone}")
    print(f"  สถานะ    {mark(pr['last']['status'])} · ล่าสุด {pr['at']}" + (f" · รวม ${pr['cost']:.2f}" if pr["cost"] else ""))
    print("  ประวัติงาน")
    for it in pr["items"]:
        if it["kind"] == "claude":
            who = f"{engine_name(it.get('engine', 'claude'))} {short(it['model'], 14):<6} session {it['session'][:8]} run {it['run']}"
            extra = f" · ${it['cost']:.2f}" if it.get("cost") else ""
            extra += f" · ยังไม่ผ่าน: {short(', '.join(it['failing']), 60)}" if it.get("failing") else ""
        else:
            who = f"Flow   {Path(it['run_dir']).name[:15]}"
            extra = f" · รายงาน {it['report']}" if it.get("report") else ""
        print(f"    {it['at'][5:16]}  {mark(it['status']):<14} {who}{extra}")
        if it.get("task"):
            print(f"                 {short(it['task'], 90)}")
    if pr["checks"]:
        print("  checks (locked, session ล่าสุด)")
        for c in pr["checks"]:
            print(f"    · {short(c, 100)}")
    run = pr["running"]
    sessions = [sid for sid in pr["sessions"] if not sid.startswith("(")]
    if not run and sessions:
        print(f"  ต่องาน    code_run.py --workdir {shlex.quote(pr['workdir'])} --model <sonnet|local|…> "
              f"<<'BRIEF' … BRIEF   (ต่อ session {sessions[-1][:8]} ให้เอง)\n"
              f"  ย้อนแก้   code_run.py --undo {shlex.quote(pr['name'])}   ·   ดู diff: code_run.py --diff {shlex.quote(pr['name'])}")
    print()
    if run:   # a person in a terminal follows it live (same view as the window); Sith gets a snapshot
        live = sys.stdout.isatty()
        if not live:
            print("ขั้นตอนจนถึงตอนนี้ (ยังทำอยู่):")
        return watch(Path(run.get("live") or STATE_DIR / "live.jsonl"), int(run["pid"]), follow=live)
    last = pr["last"]
    if last["kind"] == "flow":
        print(f"งานล่าสุดเป็นของทีม Flow — รายละเอียด: hflow --status {last['run_dir']}")
        return 0
    last_live = STATE_DIR / last["session"] / f"run{last['run']}" / "live.jsonl"
    source = last_live if last_live.exists() else transcript(last["session"], pr["workdir"])
    if not source:
        print("(ไม่มีบันทึกขั้นตอนของงานล่าสุด)")
        return 0
    print(f"ขั้นตอนล่าสุด ({'run ' + str(last['run']) if source == last_live else 'Claude transcript'}):")
    return watch(source, None, follow=False)


def run_checks(checks: list[str], workdir: Path, log_dir: Path) -> list[dict]:
    log_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for i, cmd in enumerate(checks, 1):
        res = flow_gate.run_cmd(cmd, workdir)
        (log_dir / f"check{i}.log").write_text(f"$ {cmd}\n# exit {res['exit']} in {res['secs']}s\n\n{res['output']}",
                                               encoding="utf-8")
        results.append({"check": cmd, "result": "pass" if res["exit"] == 0 else "refused" if res["refused"] else "fail",
                        "exit": res["exit"], "tail": " ".join(res["output"].split())[-200:]})
    return results


# --------------------------------------------------------------------------- harness parts
LOCK_DIR = STATE_DIR / "locks"
TEST_CMD_TIMEOUT = 300
PLAN_PREFIX = ("PLAN ONLY — do not create, edit or delete any file in this run (the harness reverts any "
               "change). Explore the code you need, then reply with:\n"
               "1. What you found (relevant files, how it works now)\n"
               "2. The plan: numbered steps, each naming the files to change\n"
               "3. Risks and open questions for the user\n"
               "4. How to verify: shell commands that fail now and pass when it is done\n\n")


def workdir_lock(workdir: Path) -> tuple[Path | None, dict]:
    """Take the folder's lock; (None, holder) when another live code_run.py holds it."""
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    lock = LOCK_DIR / (re.sub(r"[^\w.-]", "_", workdir.name)[:40] + "-" +
                       hashlib.sha1(str(workdir).encode()).hexdigest()[:12] + ".json")
    try:
        holder = json.loads(lock.read_text(encoding="utf-8"))
        if holder.get("pid") != os.getpid() and alive(int(holder.get("pid", 0))):
            return None, holder
    except (OSError, ValueError):
        pass
    lock.write_text(json.dumps({"pid": os.getpid(), "workdir": str(workdir), "at": time.time()}), encoding="utf-8")
    return lock, {}


def detect_tests(workdir: Path) -> list[str]:
    """The project's own test command(s), for the regression baseline (none for a new/empty folder)."""
    found = []
    pkg = workdir / "package.json"
    if pkg.is_file():
        try:
            test = (json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}).get("test", "")
        except ValueError:
            test = ""
        if test and "no test specified" not in test and (workdir / "node_modules").is_dir():
            found.append("npm test --silent")
    py_tests = any(workdir.glob("test_*.py")) or any(workdir.glob("*_test.py")) or \
        any((workdir / d).is_dir() and any((workdir / d).rglob("test_*.py")) for d in ("tests", "test"))
    if py_tests and subprocess.run([sys.executable, "-c", "import pytest"], capture_output=True).returncode == 0:
        found.append("python3 -m pytest -q -x -p no:cacheprovider")
    if (workdir / "go.mod").is_file() and shutil.which("go"):
        found.append("go test ./...")
    mk = workdir / "Makefile"
    if mk.is_file() and re.search(r"(?m)^test:", mk.read_text(encoding="utf-8", errors="replace")) and not found:
        found.append("make test")
    return found[:2]


def run_tests(cmds: list[str], workdir: Path) -> dict[str, bool]:
    return {c: flow_gate.run_cmd(c, workdir, timeout=TEST_CMD_TIMEOUT)["exit"] == 0 for c in cmds}


def project_rules(workdir: Path, engine: engines.Engine) -> tuple[str, str]:
    """(system-prompt addition, brief prefix) so every engine sees the project's AGENTS.md / CLAUDE.md:
    Claude Code reads CLAUDE.md itself, Codex AGENTS.md, Hermes both."""
    agents, claude_md = workdir / "AGENTS.md", workdir / "CLAUDE.md"
    read = lambda p: p.read_text(encoding="utf-8", errors="replace")[:8000]   # noqa: E731
    if engine.kind == "claude" and agents.is_file() and not claude_md.is_file():
        return "Project rules from AGENTS.md:\n" + read(agents), ""
    if engine.kind == "codex" and claude_md.is_file() and not agents.is_file():
        return "", "## Project rules (CLAUDE.md)\n" + read(claude_md) + "\n\n"
    return "", ""


def working_agreement(workdir: Path, checks: list[str], tests: list[str]) -> str:
    lines = ["", "", "## Working agreement (from the harness that runs you)",
             f"- Work only inside {workdir}. Read the relevant code first; keep the change as small as the task "
             "allows and match the project's style.",
             "- Do not commit, push, install packages, or delete files the task does not need deleted."]
    if checks:
        lines.append("- When you finish, the harness runs these acceptance checks itself (sandboxed, no network). "
                     "Make them pass by fixing the work — never by editing the checks, the tests or fixtures they use:")
        lines += [f"    {c}" for c in checks]
    if tests:
        lines.append("- The project's tests must still pass afterwards: " + " · ".join(tests))
    lines.append("- Run the checks/tests yourself before you finish if you can. End with: files changed, what you "
                 "ran and its result, and what you did not test.")
    return "\n".join(lines) + "\n"


def touched_check_files(changed: list[str], checks: list[str]) -> list[str]:
    """Changed files that a check reads by name (a test edited to pass is not a fix)."""
    return sorted(p for p in changed if any(re.search(rf"(^|[\s/'\"]){re.escape(p)}($|[\s'\"])", c)
                                             or re.search(rf"(^|[\s/'\"]){re.escape(Path(p).name)}($|[\s'\"])", c)
                                             for c in checks) and re.search(r"test|spec|fixture|check", p, re.I))


def run_engine(engine: engines.Engine, cmd: list[str], stdin: str | None, workdir: Path, timeout: int,
               progress: Progress) -> tuple[dict, str, str]:
    """Run one engine, translating its events for the live view; returns (result event, raw tail, stderr)."""
    proc = subprocess.Popen(cmd, cwd=workdir, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
                            start_new_session=True, env=engines.env_for(engine))
    progress.info["child"] = proc.pid           # --cancel stops this process group
    progress.marker.write_text(json.dumps(progress.info, ensure_ascii=False), encoding="utf-8")
    if stdin is not None:
        def feed() -> None:
            try:
                proc.stdin.write(stdin)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        threading.Thread(target=feed, daemon=True).start()
    err: list[str] = []
    threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True).start()
    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        stop_group(proc.pid)

    timer = threading.Timer(timeout, kill)
    timer.start()
    adapter = engines.Adapter(engine)
    data: dict = {}
    tail: list[str] = []
    ran: list[str] = []            # shell commands the engine ran (did it test anything itself?)
    try:
        for raw in proc.stdout:
            tail = (tail + [raw])[-20:]
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            for out in adapter.feed(event):
                for part in ((out.get("message") or {}).get("content") or []) if out.get("type") == "assistant" else []:
                    if isinstance(part, dict) and part.get("type") == "tool_use" and \
                            str(part.get("name", "")).lower() in ("bash", "terminal", "execute_code", "command_execution"):
                        ran.append(str((part.get("input") or {}).get("command") or (part.get("input") or {}).get("code") or ""))
                # the final result event (stream-json), or a single plain JSON object (older/fake CLIs)
                if out.get("type") == "result" or ("type" not in out and ("result" in out or "session_id" in out)):
                    data = out
                progress.event(out)
        proc.wait()
    finally:
        timer.cancel()
    stderr = "".join(err)
    if not data.get("session_id"):
        m = re.search(r"session_id:\s*(\S+)", stderr)
        if m or adapter.session:
            data = dict(data, session_id=(m.group(1) if m else adapter.session))
    if not data and engine.kind != "claude":
        data = {"result": adapter.last_text or stderr[-500:], "session_id": adapter.session,
                "is_error": proc.returncode != 0, "num_turns": adapter.turns}
    if timed_out.is_set():
        stderr = f"timed out after {timeout}s"
        progress.say(f"⏱ หมดเวลา ({timeout}s)")
    data = dict(data, _ran=ran) if data else data
    return data, "".join(tail), stderr


LOOK_ONLY = re.compile(r"^\s*(cd\s+\S+\s*&&\s*)?(ls|pwd|cat|head|tail|find|tree|wc|echo|which|file|stat|"
                       r"git\s+(status|diff|log|show))\b")
NOT_TESTED = re.compile(r"(?im)^\W*(not tested|untested|didn'?t test|did not test)[^\n]*\n((?:[ \t]*[-*•].*\n?){1,6})")


def tested_itself(ran: list[str]) -> bool:
    """The engine ran something beyond looking around (a test, the program, a check)."""
    return any(cmd.strip() and not LOOK_ONLY.match(cmd) for cmd in ran)


def token_summary(engine: engines.Engine, usage) -> dict:
    if not isinstance(usage, dict):
        return {}
    if engine.kind == "hermes":
        return {"in": usage.get("input", 0), "out": usage.get("output", 0)}
    return {"in": sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                        "cache_creation_input_tokens", "cached_input_tokens")),
            "out": int(usage.get("output_tokens") or 0)}


REVIEW_PROMPT = """You are reviewing a change another AI model just made. You did not write it. Do NOT edit
any file — only read, run read-only commands, and judge.

## The task it was given
{brief}

## Acceptance checks (already run by the harness: all pass)
{checks}

## The change (unified diff)
```diff
{diff}
```

Look for: wrong behaviour against the task, bugs, crashes on edge cases, security problems, tests or
checks weakened to pass, missing pieces of the task. Ignore style and taste.
Reply with ONLY one JSON object, no prose around it:
{{"verdict": "approve" | "changes", "findings": [{{"severity": "blocker" | "major" | "minor", "file": "...",
"line": 0, "issue": "...", "fix": "..."}}]}}
"""


def parse_review(text: str) -> dict | None:
    for m in re.finditer(r"\{", text or ""):
        depth = 0
        for j in range(m.start(), len(text)):
            depth += {"{": 1, "}": -1}.get(text[j], 0)
            if depth == 0:
                try:
                    obj = json.loads(text[m.start():j + 1])
                except ValueError:
                    break
                if isinstance(obj, dict) and "verdict" in obj:
                    return obj
                break
    return None


def review(implementer: engines.Engine, spec: str, workdir: Path, before: str, after: str, brief: str,
           checks: list[str], progress: Progress, cfg: dict, pstack: bool = False) -> dict:
    """Cross-model review of the run's diff (read-only). Never fails the run by itself being broken."""
    try:
        rev = engines.parse(spec, cfg)
    except engines.SpecError as exc:
        return {"status": "skipped", "why": str(exc)}
    if rev.kind == "antigravity":
        return {"status": "skipped", "why": engines.ANTIGRAVITY_UNSUPPORTED}
    if (rev.kind, rev.model, rev.preset) == (implementer.kind, implementer.model, implementer.preset):
        return {"status": "skipped", "why": f"reviewer {rev.spec} is the same model that wrote the change"}
    verdict, why = engines.preflight(rev, quick=True)
    if verdict:
        return {"status": "skipped", "why": f"reviewer {rev.spec} unavailable: {why}"}
    diff = snapshot.patch(workdir, before, after, limit=40_000)
    prompt = REVIEW_PROMPT.format(brief=brief[:6000], checks="\n".join(checks) or "(none)", diff=diff)
    if pstack:
        prompt += ("\nPStack /interrogate evidence: in each finding JSON object include "
                   "\"evidence_kind\": \"reproduced\" | \"static\", \"command\": \"...\", "
                   "\"observed\": \"...\", \"expected\": \"...\". Use \"reproduced\" only if you actually "
                   "executed the command against this revision and observed the failure. Missing runtime "
                   "access is a gap, not a pass. Keep unrun concerns labeled \"static\"; never fabricate "
                   "execution. Do not start another coding loop.\n")
    if rev.kind == "hermes":
        engines.point_coder(rev, timeout=600)
    cmd, stdin = engines.build(rev, prompt, workdir, max_turns=12, timeout=600, read_only=True)
    progress.say(f"🔍 review โดย {rev.label}")
    data, _, err = run_engine(rev, cmd, stdin, workdir, 600, progress)
    after_review = snapshot.take(workdir, "after review")
    out: dict = {"status": "done", "by": rev.spec}
    if after_review and after_review != after and snapshot.changes(workdir, after, after_review):
        undone = snapshot.undo(workdir, after, after_review)
        out["reverted_reviewer_edits"] = undone["restored"] + undone["removed"]
    parsed = parse_review(str(data.get("result", "")))
    if data.get("is_error") or parsed is None:
        out.update(status="skipped", why="review failed or unreadable: " + short(str(data.get("result") or err), 160))
        return out
    findings = [f for f in parsed.get("findings") or [] if isinstance(f, dict)]
    out["findings"] = findings
    out["blocking"] = [f for f in findings if str(f.get("severity", "")).lower() in ("blocker", "major")]
    if pstack:
        out["reproduced_blocking"] = [
            f for f in out["blocking"] if str(f.get("evidence_kind", "")).lower() == "reproduced"
        ]
        out["static_blocking"] = [
            f for f in out["blocking"] if str(f.get("evidence_kind", "")).lower() != "reproduced"
        ]
    out["verdict"] = "changes" if out["blocking"] else "approve"
    progress.say(f"🔍 review: {out['verdict']} · {len(out['blocking'])} blocking / {len(findings)} findings")
    return out


def alternatives(cfg: dict, skip: str = "") -> list[str]:
    return [f"{r['spec']} ({r['cost']})" for r in engines.usable(cfg) if r["ok"] and r["spec"] != skip][:8]


def pick_engine(spec: str, cfg: dict, allow_fallback: bool) -> tuple[engines.Engine | None, dict]:
    """The engine to run: the one asked for, or the first working one of CODE_FALLBACK."""
    eng = engines.parse(spec, cfg)
    verdict, why = engines.preflight(eng)
    if not verdict:
        return eng, {}
    tried = [{"engine": eng.spec, "verdict": verdict, "why": why}]
    if allow_fallback and eng.kind != "antigravity" and verdict != "NOT_LOGGED_IN":
        for alt in [a.strip() for a in cfg.get("CODE_FALLBACK", "").split(",") if a.strip()]:
            try:
                cand = engines.parse(alt, cfg)
            except engines.SpecError:
                continue
            if cand.kind == "antigravity" or cand.spec == eng.spec:
                continue
            v, w = engines.preflight(cand)
            if not v:
                return cand, {"fallback_from": eng.spec, "fallback_why": why, "fallback_to": cand.spec}
            tried.append({"engine": cand.spec, "verdict": v, "why": w})
    return None, {"verdict": verdict, "why": why, "tried": tried}


def engine_of(state: dict) -> str:
    return state.get("engine") or "claude:" + str((state.get("runs") or [{}])[-1].get("model", "sonnet"))


def find_last_run(ref: str) -> tuple[dict | None, str, dict | None, int]:
    """(project, session id, state, run index) of the newest run that has snapshots and was not undone."""
    proj = find_project(ref)
    if not proj:
        return None, "", None, -1
    for sid in reversed([s for s in proj["sessions"] if not s.startswith("(")]):
        state = load_state(sid)
        for i in range(len(state.get("runs", [])) - 1, -1, -1):
            run = state["runs"][i]
            if run.get("snap_before") and run.get("snap_after") and not run.get("undone"):
                return proj, sid, state, i
    return proj, "", None, -1


def cmd_undo(ref: str) -> int:
    proj, sid, state, i = find_last_run(ref)
    if not state:
        print(json.dumps({"verdict": "NOTHING_TO_UNDO", "message": "no run with a snapshot for "
                          + (repr(ref) if ref else "the latest project")}, ensure_ascii=False))
        return 1
    if any(r.get("workdir") == state["workdir"] for r in running_now()):
        print(json.dumps({"verdict": "BUSY", "message": "a run is still working in this folder — --cancel first"}))
        return 1
    run, workdir = state["runs"][i], Path(state["workdir"])
    done = snapshot.undo(workdir, run["snap_before"], run["snap_after"])
    run["undone"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_state(sid, state)
    print(json.dumps({"verdict": "UNDONE", "workdir": str(workdir), "run": run.get("at"), "brief": run.get("brief"),
                      **done, "note": ("files edited after that run were left as they are: " + ", ".join(done["conflicts"]))
                      if done["conflicts"] else "the folder is back as it was before that run"},
                     ensure_ascii=False, indent=1))
    return 0


def cmd_diff(ref: str) -> int:
    proj, sid, state, i = find_last_run(ref)
    if not state:
        print("ไม่มี run ที่มี snapshot ให้ดู diff")
        return 1
    run = state["runs"][i]
    w = Path(state["workdir"])
    print(f"# {w.name} · run {run.get('at')} · {run.get('engine') or run.get('model')} · {run.get('verdict')}\n"
          f"# {run.get('brief', '')}\n")
    print(snapshot.stat(w, run["snap_before"], run["snap_after"]) or "(no file changes)")
    print()
    print(snapshot.patch(w, run["snap_before"], run["snap_after"], limit=30_000))
    return 0


def cmd_engines() -> int:
    cfg = engines.models_cfg()
    rows = engines.usable(cfg)
    print("Coding engines (code_run.py --model …)\n")
    for r in rows:
        print(f"  {'✓' if r['ok'] else '✗'} {r['spec']:<20} {r.get('cost', ''):<20} {'' if r['ok'] else short(r['why'], 70)}")
    print("\nGoogle Antigravity (agy)")
    verdict, why, models = engines.discover_antigravity()
    if verdict:
        print(f"  ✗ {verdict}: {why}")
    for slug, label in models.items():
        print(f"  ✗ antigravity:{slug}  {label}  (pricing unknown; execution unsupported)")
    print(f"  {engines.ANTIGRAVITY_UNSUPPORTED}.")
    print("\nshortcuts in config/models.env:")
    for k in ("CODE_LOCAL", "CODE_API", "CODE_REVIEWER", "CODE_FALLBACK"):
        print(f"  {k:<14} = {cfg.get(k, '') or '(not set)'}")
    return 0


def antigravity_doctor(spec: str | None) -> int:
    # Keep this local. Native discovery is a separate command that starts agy.
    if not spec or spec.partition(":")[0].lower() != "antigravity":
        return fail("Antigravity doctor requires an explicit --model antigravity:<model>")
    try:
        engine = engines.parse(spec, {})
    except engines.SpecError as exc:
        return fail(str(exc))
    print(json.dumps({
        "verdict": "BLOCKED",
        "probe": "doctor",
        "engine": engine.spec,
        "model": engine.model,
        "reason": "PROVIDER_BOUNDARY_UNVERIFIED",
        "missing_evidence": ["whole_process_isolation", "protected_native_auth", "synthetic_filesystem_scope",
                             "provider_only_egress"],
        "message": "This build has no qualified Antigravity provider boundary. No provider process started.",
    }, ensure_ascii=False))
    return 9


def main(default_engine: str = "") -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workdir", type=Path)
    ap.add_argument("--model", help="engine:model — sonnet / opus / haiku (Claude Code), hermes:<PRESET> or just "
                                    "<PRESET>, codex:<PRESET>, antigravity:<model> (discovery only), "
                                    "local / api (models.env CODE_LOCAL / CODE_API)")
    ap.add_argument("--resume", metavar="SESSION_ID")
    ap.add_argument("--new", action="store_true", help="start a fresh session instead of continuing the folder's last one")
    ap.add_argument("--check", action="append", default=[], help="acceptance command, exit 0 = pass (repeatable)")
    ap.add_argument("--playbook", choices=tuple(pstack_workflow.PLAYBOOKS),
                    help="PStack for Hermes workflow, separate from Sith Flow")
    ap.add_argument("--playbooks", action="store_true", help="list PStack playbooks without inference")
    ap.add_argument("--runtime-check", action="append", default=[],
                    help="locked command exercising real behavior (repeatable); PStack needs one for PASS")
    ap.add_argument("--allow", action="append", default=[], metavar="'Bash(cmd *)'", help="extra tool pattern (Claude)")
    ap.add_argument("--plan", action="store_true", help="read-only planning run: explore and return a plan, no edits")
    ap.add_argument("--review", metavar="ENGINE", help="reviewer for this run (default CODE_REVIEWER in models.env)")
    ap.add_argument("--no-review", action="store_true", help="skip the cross-model review")
    ap.add_argument("--no-regress", action="store_true", help="skip the project's own tests before/after")
    ap.add_argument("--no-fallback", action="store_true", help="never switch to a CODE_FALLBACK engine")
    ap.add_argument("--max-turns", type=int, help="default 30 (Claude 20)")
    ap.add_argument("--timeout", type=int, help="seconds, default 900 (1800 for hermes/codex)")
    ap.add_argument("--no-watch", action="store_true", help="do not open the live-progress Terminal window")
    ap.add_argument("--watch", type=Path, metavar="LIVE_JSONL",
                    help="live view of a run (runs/claude/live.jsonl or a Claude Code transcript), like hflow --watch")
    ap.add_argument("--pid", type=int, help="with --watch: stop when this process exits")
    ap.add_argument("--sessions", "--projects", action="store_true",
                    help="list projects (folders) the engines / the Flow team worked on; pick one in a terminal")
    ap.add_argument("--show", nargs="?", const="", metavar="N|FOLDER|ID",
                    help="one project: its work history, checks, last steps (default: latest); live while running")
    ap.add_argument("--cancel", nargs="?", const="", metavar="N|FOLDER",
                    help="stop the run in progress (all, or the one for this folder / row)")
    ap.add_argument("--undo", nargs="?", const="", metavar="N|FOLDER",
                    help="restore the files the last run changed (edits made after it are kept)")
    ap.add_argument("--diff", nargs="?", const="", metavar="N|FOLDER", help="what the last run changed")
    ap.add_argument("--engines", action="store_true", help="which engines / models can run now, and their cost")
    ap.add_argument("--antigravity-probe", choices=("doctor",),
                    help="report live prerequisites locally; requires --model antigravity:<model>")
    ap.add_argument("--open", action="store_true",
                    help="with --sessions/--show: also open it in a Terminal window (pick / follow there)")
    args = ap.parse_args()
    if args.antigravity_probe:
        if any(value != ap.get_default(key) for key, value in vars(args).items()
               if key not in ("antigravity_probe", "model")):
            return fail("--antigravity-probe doctor accepts only --model")
        return antigravity_doctor(args.model)
    if args.playbooks:
        print(json.dumps(pstack_workflow.PLAYBOOKS, ensure_ascii=False, indent=2))
        return 0
    if args.watch:
        return watch(args.watch.expanduser(), args.pid)
    if args.engines:
        return cmd_engines()
    if args.open and (args.sessions or args.show is not None):
        argv = ("--sessions",) if args.sessions else ("--show", args.show) if args.show else ("--show",)
        opened = open_window("Coding — projects", STATE_DIR / "sessions.command", *argv)
        print("เปิดหน้าต่าง Terminal แล้ว (เลือกหมายเลขในหน้าต่างนั้นได้)\n" if opened
              else "เปิดหน้าต่างไม่ได้ (ไม่ใช่ macOS?) — แสดงผลที่นี่แทน\n")
    if args.cancel is not None:
        return cancel_runs(args.cancel or (str(args.workdir.expanduser().resolve()) if args.workdir else ""))
    if args.undo is not None:
        return cmd_undo(args.undo or (str(args.workdir.expanduser().resolve()) if args.workdir else ""))
    if args.diff is not None:
        return cmd_diff(args.diff or (str(args.workdir.expanduser().resolve()) if args.workdir else ""))
    if args.sessions:
        return list_sessions()
    if args.show is not None:
        return show_session(args.show)
    args.model = args.model or default_engine
    if not args.workdir or not args.model:
        ap.error("--workdir and --model are required")
    cfg = engines.models_cfg()
    try:
        wanted = engines.parse(args.model, cfg)
    except engines.SpecError as exc:
        return fail(str(exc))
    workdir = args.workdir.expanduser().resolve()
    if not workdir.is_dir():
        return fail(f"workdir does not exist: {workdir}")
    if workdir in (Path.home().resolve(), Path("/")):
        return fail("refusing to run a coding engine on the home folder or /")
    brief = sys.stdin.read().strip()
    if not brief:
        return fail("empty brief on stdin")
    if wanted.kind == "antigravity":
        # Stop before touching project history or checks, including dry runs and resumes.
        verdict, why = engines.preflight(wanted)
        if verdict != "ENGINE_UNSUPPORTED":
            why += f". {engines.ANTIGRAVITY_UNSUPPORTED}"
        print(json.dumps({"verdict": verdict, "engine": wanted.spec, "model": wanted.model,
                          "message": f"{why}. No coding run started."}, ensure_ascii=False))
        return 6 if verdict == "NOT_LOGGED_IN" else 9
    try:
        tools = BASE_TOOLS + extra_tools(args.allow)
    except ValueError as exc:
        return fail(str(exc))

    # ---- session: continue the folder's last one; a different engine keeps its checks and round count
    if args.resume and not load_state(args.resume):
        proj = find_project(args.resume)      # '3' (row of --sessions), a folder name or an id prefix
        sessions = [sid for sid in (proj or {}).get("sessions", []) if not sid.startswith("(")]
        if proj and sessions and not proj["running"]:
            args.resume = next((sid for sid in sessions if sid.startswith(args.resume)), sessions[-1])
    auto_resumed = False
    if not args.resume and not args.new:
        args.resume = last_session(workdir) or None
        auto_resumed = bool(args.resume)
    state = load_state(args.resume) if args.resume else {}
    if args.resume and not state:
        return fail(f"unknown session {args.resume} (not started through code_run.py)")
    runs = state.get("runs", [])
    if task_runs(runs) >= MAX_RUNS:
        print(json.dumps({"verdict": "STOP_ROUNDS", "session_id": args.resume, "runs": len(runs),
                          "message": f"{MAX_RUNS} runs without a PASS; report to the user instead of retrying "
                                     "(or start over with --new if the user asks)"},
                         ensure_ascii=False))
        return 3

    lock, holder = workdir_lock(workdir)
    if lock is None:
        print(json.dumps({"verdict": "BUSY", "message": f"another run is working in this folder (pid {holder.get('pid')}); "
                          "wait for it, or --cancel it first"}, ensure_ascii=False))
        return 10
    try:
        return run_task(args, cfg, wanted, workdir, brief, tools, state, runs, auto_resumed)
    finally:
        lock.unlink(missing_ok=True)


def run_task(args, cfg: dict, wanted: engines.Engine, workdir: Path, brief: str, tools: list[str], state: dict,
             runs: list[dict], auto_resumed: bool) -> int:
    # Keep a playbook across follow-ups, but do not apply it to a new task after PASS.
    playbook = args.playbook or (runs[-1].get("playbook") if runs and runs[-1].get("verdict") != "PASS" else None)
    runtime_checks = list(dict.fromkeys((runs[-1].get("runtime_checks", [])
                                        if runs and runs[-1].get("verdict") != "PASS" else [])
                                       + args.runtime_check))
    requested_checks = list(dict.fromkeys(args.check + runtime_checks))
    # Checks are locked at the first run; later runs may add checks, never drop them.
    # Locked checks that can never fail (from before these rules existed) prove nothing: drop them.
    dropped = [c for c in state.get("checks", []) if ALWAYS_PASS.search(c.strip()) or NEVER_ENDS.search(c)
               or all(trivial(part) for part in re.split(r"&&|\|\||;|\|", c) if part.split())
               or bad_check(c, workdir)]   # locked before a rule existed that now refuses it
    checks = [c for c in dict.fromkeys(state.get("checks", []) + requested_checks) if c not in dropped]
    problems = [f"--check {c!r}: {why}" for c in requested_checks if (why := bad_check(c, workdir))]
    was_empty = not any(workdir.iterdir())
    if not problems and was_empty:
        # On an empty folder a check that already passes proves nothing about the work.
        problems = [f"--check {c!r}: already passes on the empty folder, so it proves nothing"
                    for c in requested_checks if flow_gate.run_cmd(c, workdir, timeout=30)["exit"] == 0]
    if problems:
        return fail("; ".join(problems) + ". A check must fail if the work is missing or broken, e.g. "
                    "--check \"test -s index.html && node --check game.js\" or --check \"python3 -c "
                    "'from median import median as m; assert m([1,2,3,4]) == 2.5'\"")

    if os.environ.get("HFLOW_DRY_RUN") == "1":
        log = Path(os.environ.get("HFLOW_DRY_RUN_LOG", ROOT / "runs" / ".dry-run.jsonl"))
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.time(), "tool": "claude_run", "engine": wanted.spec,
                                 "workdir": str(workdir), "model": wanted.model if wanted.kind == "claude"
                                 else wanted.spec, "checks": checks, "resume": args.resume, "plan": args.plan,
                                 "tools": tools, "playbook": playbook, "runtime_checks": runtime_checks}, ensure_ascii=False) + "\n")
        print(json.dumps({"verdict": "DRY_RUN", "engine": wanted.spec, "model": wanted.model, "checks": checks,
                          "playbook": playbook, "runtime_checks": runtime_checks},
                         ensure_ascii=False))
        return 0

    engine, picked = pick_engine(wanted.spec, cfg, not args.no_fallback)
    if engine is None:
        verdict = picked["verdict"]
        out = {"verdict": verdict, "engine": wanted.spec, "message": picked["why"] + ". Nothing was run.",
               "alternatives_now": alternatives(cfg, wanted.spec)}
        if verdict == "NOT_LOGGED_IN" and wanted.kind == "claude":
            out["message"] = ("the claude CLI is not logged in: tell the user to run `claude /login` once in Terminal "
                              "(their own Claude account), then send the task again. Do not retry before that.")
            print(json.dumps(out, ensure_ascii=False))
            return 6
        out["next"] = ("Tell the user which engine is down and why, and offer the alternatives_now (say which are "
                       "free, quota or paid). Do not pick a paid one for them.")
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 9
    # The engine's own session id only works for that engine: a switch starts a new session that keeps
    # the folder's locked checks and run history (the round cap counts across engines).
    resume = args.resume if args.resume and engine_of(state).split(":")[0] == engine.kind else ""
    switched_from = engine_of(state) if args.resume and not resume else ""
    max_turns = args.max_turns or (20 if engine.kind == "claude" else 30)
    timeout = args.timeout or (1800 if engine.kind != "claude" else 900)
    tests = [] if args.no_regress or was_empty or args.plan else [t for t in detect_tests(workdir) if t not in checks]
    started = time.time()
    progress = Progress(STATE_DIR / "live" / f"{os.getpid()}.log",
                        {"model": engine.model or engine.spec, "engine": engine.spec, "label": engine.label,
                         "workdir": str(workdir), "brief": brief, "session": resume or "", "max_turns": max_turns},
                        watch=not args.no_watch and os.environ.get("HFLOW_NO_WATCH") != "1")
    if picked.get("fallback_to"):
        progress.say(f"↪ {picked['fallback_from']} ใช้ไม่ได้ ({picked['fallback_why']}) → ใช้ {engine.spec} แทน")
    snap_before = snapshot.take(workdir, f"before {time.strftime('%Y-%m-%d %H:%M:%S')}")
    baseline = run_tests(tests, workdir) if tests else {}
    if baseline:
        progress.say("baseline tests: " + ", ".join(f"{'✓' if ok else '✗'} {c}" for c, ok in baseline.items()))
    if engine.kind == "hermes":
        note = engines.point_coder(engine, timeout=timeout)
        if note:
            progress.say("⚙ " + note)
    system_extra, prefix = project_rules(workdir, engine)
    task_text = (PLAN_PREFIX + brief) if args.plan else (prefix + brief + working_agreement(
        workdir, checks, [t for t, ok in baseline.items() if ok]))
    if playbook:
        task_text += pstack_workflow.instructions(playbook, planning=args.plan)
    cmd, stdin = engines.build(engine, task_text, workdir, resume=resume, tools=tools, max_turns=max_turns,
                               timeout=timeout, read_only=args.plan, extra_system=system_extra)
    data, out, err = run_engine(engine, cmd, stdin, workdir, timeout, progress)
    snap_after = snapshot.take(workdir, f"after {time.strftime('%Y-%m-%d %H:%M:%S')}")
    changed = snapshot.changes(workdir, snap_before, snap_after) if snap_before and snap_after else []

    cancel_mark = RUNNING_DIR / f"{os.getpid()}.cancel"
    if cancel_mark.exists():
        cancel_mark.unlink(missing_ok=True)
        progress.say("■ ยกเลิกโดยผู้ใช้")
        progress.end("CANCELLED")
        print(json.dumps({"verdict": "CANCELLED", "engine": engine.spec, "model": engine.model,
                          "session_id": data.get("session_id") or progress.info.get("session") or resume,
                          "secs": round(time.time() - started), "changed_files": [p for _, p in changed],
                          "message": "stopped by --cancel; not counted as a run. Changes already made stay (undo: "
                                     "code_run.py --undo)."}, ensure_ascii=False))
        if snap_before and snap_after and changed:
            runs.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "model": engine.model, "engine": engine.spec,
                         "verdict": "CANCELLED", "failing": [], "brief": headline(brief),
                         "snap_before": snap_before, "snap_after": snap_after,
                         "playbook": playbook, "runtime_checks": runtime_checks})
            sid = data.get("session_id") or progress.info.get("session") or resume
            if sid:
                save_state(sid, {"workdir": str(workdir), "checks": checks, "runs": runs, "engine": engine.spec})
        return 8
    result_text = str(data.get("result", "")) or out[-1000:]
    session = data.get("session_id") or resume
    report = {"engine": engine.spec, "model": engine.model, "session_id": session, "run": len(runs) + 1,
              "max_runs": MAX_RUNS, "is_error": bool(data.get("is_error", True)), "num_turns": data.get("num_turns"),
              "total_cost_usd": data.get("total_cost_usd"), "secs": round(time.time() - started),
              "result": result_text[-1500:]}
    if playbook:
        report["workflow"] = {"name": "pstack-hermes", "playbook": playbook}
    if picked.get("fallback_to"):
        report["fallback"] = f"{picked['fallback_from']} was unavailable ({picked['fallback_why']}); used {engine.spec}"
    if switched_from:
        report["switched_engine"] = (f"this folder's session was on {switched_from}; {engine.spec} started its own "
                                     "session and kept the locked checks + round count")
    if data.get("usage"):
        report["tokens"] = token_summary(engine, data["usage"])
    usage = data.get("modelUsage") if isinstance(data.get("modelUsage"), dict) else {}
    if usage:   # the model that did most of the work (Claude Code also uses a small model for chores)
        report["model_id"] = max(usage, key=lambda m: (usage[m] or {}).get("costUSD", 0)
                                 if isinstance(usage[m], dict) else 0)

    def finish(code: int) -> int:
        progress.end(report["verdict"])
        print(json.dumps(report, ensure_ascii=False))
        return code

    if engine.kind == "claude" and LIMIT_RE.search(result_text + "\n" + (err or "")[-2000:]) \
            and (report["is_error"] or not data):
        report.update(verdict="LIMIT", message="Claude plan usage limit reached: stop, do not retry; tell the user "
                                               "when it resets if the result says",
                      alternatives_now=alternatives(cfg, engine.spec))
        return finish(5)
    if engine.kind == "claude" and LOGIN_RE.search(result_text[:300]):
        report.update(verdict="NOT_LOGGED_IN", message="the claude CLI is not logged in: tell the user to run "
                                                       "`claude /login` once in Terminal, then send the task again")
        return finish(6)
    if engine.kind != "claude" and report["is_error"] and not changed and \
            engines.provider_error(result_text + " " + (err or "")[-1500:]):
        report.update(verdict="PROVIDER_ERROR", message=f"{engine.spec}'s model server failed mid-run "
                      f"({short(result_text or err, 160)}); nothing was changed, not counted as a run",
                      alternatives_now=alternatives(cfg, engine.spec))
        return finish(9)
    if not session and not changed:
        report.update(verdict="ERROR", error=(err or out)[-800:])
        return finish(2)
    session = session or f"{engine.kind}-{int(started)}"

    log_dir = STATE_DIR / session / f"run{len(runs) + 1}"
    report["live_log"] = str(progress.log)
    if progress.window:
        report["live_window"] = "opened a Terminal window with the engine's live progress"
    if snap_before and snap_after:
        report["changed_files"] = [f"{st} {p}" for st, p in changed][:60]
        report["undo"] = "code_run.py --undo " + shlex.quote(str(workdir))
    else:
        report["snapshot"] = "unavailable (folder too big or git missing) — no undo for this run"
    if auto_resumed and resume:
        report["resumed"] = "auto: continued this folder's last session (use --new for a fresh one)"
    if UNTESTED_RE.search(result_text) and not tested_itself(data.get("_ran", [])):
        report["claude_untested"] = True
        report["caveat"] = ("the engine says it did not test or run its work; only the checks above are "
                            "evidence — tell the user what was not tested")
    elif (m := NOT_TESTED.search(result_text + "\n")):
        report["not_tested"] = short(" ".join(m.group(2).split()), 300)   # limits it named, for the report

    run_rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "model": engine.model, "engine": engine.spec,
               "cost": report["total_cost_usd"], "secs": report["secs"], "brief": headline(brief),
               "snap_before": snap_before, "snap_after": snap_after,
               "playbook": playbook, "runtime_checks": runtime_checks}

    if args.plan:
        if changed:
            undone = snapshot.undo(workdir, snap_before, snap_after)
            report["reverted"] = ("the planning run changed files — put back: "
                                  + ", ".join(undone["restored"] + undone["removed"]))
            run_rec["snap_after"] = ""
        plan = result_text.strip()
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "plan.md").write_text(plan + "\n", encoding="utf-8")
        report.update(verdict="ERROR" if report["is_error"] else "PLAN_READY", plan=plan[-6000:],
                      plan_file=str(log_dir / "plan.md"),
                      next="Show the user the plan in short. Big or risky change → ask them to approve it; then run "
                           "the same command without --plan and with the --check commands (it continues this "
                           "session, so the engine remembers the plan).")
        report.pop("result", None)
        progress.end(report["verdict"], keep_in=log_dir)
        runs.append(dict(run_rec, verdict=report["verdict"], failing=[]))
        save_state(session, {"workdir": str(workdir), "checks": checks, "runs": runs, "engine": engine.spec})
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0 if report["verdict"] == "PLAN_READY" else 1

    results = run_checks(checks, workdir, log_dir)
    for r in results:
        progress.say(f"{'✓' if r['result'] == 'pass' else '✗'} check: {short(r['check'], 110)}")
    failing = sorted(r["check"] for r in results if r["result"] != "pass")
    if baseline:
        now = run_tests([t for t, ok in baseline.items() if ok], workdir)
        broken = [t for t, ok in now.items() if not ok]
        report["regression"] = {"tests": list(baseline), "passed_before": [t for t, ok in baseline.items() if ok],
                                "broken_now": broken}
        if any(not ok for ok in baseline.values()):
            report["regression"]["note"] = "some project tests were already failing before this run"
        for t in broken:
            progress.say(f"✗ regression: {t} ผ่านก่อนแก้ แต่ตอนนี้ไม่ผ่าน")
        failing += [f"regression: {t}" for t in broken]
    if dropped:
        report["dropped_checks"] = dropped
    tampered = touched_check_files([p for _, p in changed], checks)
    if tampered:
        report["touched_check_files"] = tampered
    report["checks"] = results
    if playbook or runtime_checks:
        report["runtime_verification"] = pstack_workflow.runtime_evidence(runtime_checks, results)
    report["evidence"] = str(log_dir)
    diff = subprocess.run(["git", "diff", "--stat"], cwd=workdir, capture_output=True, text=True)
    report["diff_stat"] = (snapshot.stat(workdir, snap_before, snap_after) if snap_before and snap_after else
                           diff.stdout.strip() if diff.returncode == 0 else "(no snapshot, not a git repository)")[-1500:]

    previous = runs[-1]["failing"] if runs else None
    if report["is_error"] and not changed:
        verdict = "ERROR"
    elif failing and failing == previous:
        verdict = "STOP_NO_PROGRESS"
    elif failing:
        verdict = "FAIL"
    elif not checks or (playbook and report["runtime_verification"]["status"] != "pass"):
        verdict = "UNVERIFIED"
    else:
        verdict = "PASS"
    last_allowed = task_runs(runs) + 1 >= MAX_RUNS
    reviewer = args.review or cfg.get("CODE_REVIEWER", "")
    if verdict in ("PASS", "UNVERIFIED") and changed and reviewer and not args.no_review:
        rv = review(engine, reviewer, workdir, snap_before, snap_after, brief, checks, progress, cfg,
                    pstack=bool(playbook))
        report["review"] = rv
        if rv.get("blocking") and verdict == "PASS":
            if last_allowed:
                rv["note"] = "last allowed run: blocking findings are reported, not sent back"
            else:
                verdict = "REVIEW_CHANGES"
                failing = [f"review: {f.get('file', '')}: {short(f.get('issue', ''), 120)}" for f in rv["blocking"]]
    report["verdict"] = verdict
    if verdict in ("FAIL", "REVIEW_CHANGES") and last_allowed:
        report["verdict"] = "STOP_ROUNDS"
    if report["verdict"] in ("FAIL", "REVIEW_CHANGES"):
        left = MAX_RUNS - task_runs(runs) - 1
        what = "each blocking review finding (file, issue, fix)" if verdict == "REVIEW_CHANGES" else \
            "each failing check / regression and what is still missing"
        report["next"] = (f"Do not ask the user: run the follow-up now ({left} run(s) left) — same command, a brief "
                          f"that lists {what}. Ask the user only if you are unsure what they want, not for "
                          "permission to continue.")
    if report["verdict"] in ("PASS", "UNVERIFIED") and changed:
        report["undo_hint"] = "the user can say 'ย้อนกลับ' → code_run.py --undo <folder>"
    progress.end(report["verdict"], keep_in=log_dir)
    runs.append(dict(run_rec, verdict=report["verdict"], failing=failing))
    save_state(session, {"workdir": str(workdir), "checks": checks, "runs": runs, "engine": engine.spec,
                         **({"continued_from": args.resume} if switched_from else {})})
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
