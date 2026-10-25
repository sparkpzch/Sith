#!/usr/bin/env python3
"""Current jobs: everything Jedi has running or waiting right now, in one view.

  ● running   coding runs (code_run.py: Claude Code / Hermes coder / Codex) with their current step; Hermes Flow runs with the active stage
  ⛔ stuck     Flow runs blocked on the board (a worker asked something, the gate stopped, or cancelled)
  ⏰ scheduled  `hermes cron` jobs
  ✓ recent    the last few finished projects

    jobs.py            print once (Jedi uses this)
    jobs.py --live     redraw every few seconds until Ctrl+C (what the window runs)
    jobs.py --open     also open --live in a Terminal window on this Mac
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import code_run as cr  # noqa: E402

FLOW_TITLE = re.compile(r"^\[flow (\d{8}-\d{6})\]\s*([^:]+):\s*(.*)")
ACTIVE = ("running", "review")
STAGE_KEY = {"1/4": "expand", "2-3/4": "execute_verify", "4/4": "summarize"}


def board() -> list[dict]:
    try:
        proc = subprocess.run(["hermes", "kanban", "list", "--json"], capture_output=True, text=True, timeout=30)
        data = json.loads(proc.stdout) if proc.returncode == 0 else []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    return [t for t in data if isinstance(t, dict)]


def flow_jobs(tasks: list[dict]) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Flow runs that are not finished, split into (running, queued, stuck), plus other board tasks."""
    runs: dict[str, list[dict]] = {}
    other = []
    for t in tasks:
        m = FLOW_TITLE.match(str(t.get("title", "")))
        if m:
            runs.setdefault(m.group(1), []).append(dict(t, _stage=m.group(2).strip(), _task=m.group(3).strip()))
        elif t.get("status") not in ("done", "archived"):
            other.append(t)
    running, queued, stuck = [], [], []
    for run_id, cards in runs.items():
        if all(c.get("status") in ("done", "archived") for c in cards):
            continue
        run_dir = next(iter(sorted(cr.HERMES_RUNS.glob(f"{run_id}-*"))), None)
        try:
            folder = cr.project_of((run_dir / "REQUEST.md").read_text(encoding="utf-8")) if run_dir else ""
        except OSError:
            folder = ""
        job = {"run_id": run_id, "run_dir": str(run_dir) if run_dir else "", "cards": cards,
               "project": Path(folder).name if folder else (run_dir.name[16:] if run_dir
                                                             else cr.short(cards[0]["_task"].lstrip("# "), 40)),
               "task": cards[0]["_task"]}
        live = [c for c in cards if c.get("status") in ACTIVE]
        blocked = [c for c in cards if c.get("status") == "blocked"]
        if live:
            job["card"] = live[0]
            running.append(job)
        elif blocked:
            job["card"] = blocked[0]
            stuck.append(job)
        else:
            job["card"] = next((c for c in cards if c.get("status") == "ready"), cards[0])
            queued.append(job)
    return running, queued, stuck, other


def flow_activity(job: dict) -> str:
    """hflow's own 'what the worker is doing now' line (best effort)."""
    try:
        import hflow
        stage = STAGE_KEY.get(job["card"]["_stage"].split()[0], "execute_verify")
        label, now = hflow.now_line(stage, job["card"]["id"])
        return f"{label} · {now}"
    except Exception:  # noqa: BLE001 — a status view must never crash on hflow internals
        return job["card"]["_stage"]


def claude_now(info: dict) -> tuple[str, str]:
    """(current step, turn) of a running code_run.py, from its own live.jsonl."""
    view = cr.Renderer(open("/dev/null", "w"), tty=False)
    view.mute = True
    live = Path(info.get("live") or cr.STATE_DIR / "live.jsonl")
    try:
        for raw in live.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict):
                view.feed(event)
    except OSError:
        pass
    turn = f"turn {len(view.turns)}" + (f"/{view.max_turns}" if view.max_turns else "")
    if view.pending:
        label, t0 = next(iter(view.pending.values()))
        return f"{label} ({cr.fmt_secs(time.time() - t0)})", turn
    return "กำลังคิด…", turn


def cron_jobs() -> list[str]:
    try:
        proc = subprocess.run(["hermes", "cron", "list"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return []
    text = proc.stdout.strip()
    if proc.returncode != 0 or not text or text.lower().startswith("no scheduled jobs"):
        return []
    return [ln for ln in text.splitlines() if ln.strip()]


def render() -> str:
    out = [f"Jobs ตอนนี้ · {time.strftime('%H:%M:%S')}", ""]
    claude = cr.running_now()
    f_running, f_queued, f_stuck, other = flow_jobs(board())
    n = 0
    out.append("● กำลังทำ")
    for info in claude:
        n += 1
        step, turn = claude_now(info)
        who = info.get("label") or f"Claude Code ({info.get('model', '?')})"
        out.append(f"  {n}  {who}  {Path(info.get('workdir', '')).name}  ·  "
                   f"{cr.fmt_secs(time.time() - info.get('started', time.time()))}  ·  {turn}")
        out.append(f"       ⋯ {cr.short(step, 100)}")
        if info.get("brief"):
            out.append(f"       งาน: {cr.short(info['brief'], 90)}")
    for job in f_running:
        n += 1
        out.append(f"  {n}  Flow   {job['project']}  ·  run {job['run_id']}")
        out.append(f"       ⋯ {cr.short(flow_activity(job), 100)}")
        out.append(f"       งาน: {cr.short(job['task'], 90)}")
    for t in other:
        if t.get("status") in ACTIVE:
            n += 1
            out.append(f"  {n}  Kanban {t.get('assignee') or '?'}  ·  {cr.short(t.get('title', ''), 80)}")
    if not n:
        out.append("  (ไม่มีงานที่กำลังทำอยู่)")
    if f_queued:
        out += ["", "… รอคิว"]
        for job in f_queued:
            out.append(f"  ·  Flow {job['project']}  ·  {job['card']['_stage']}  ·  {cr.short(job['task'], 60)}")
    if f_stuck:
        out += ["", "⛔ ค้าง / รอคุณตัดสินใจ"]
        for job in f_stuck:
            card = job["card"]
            why = cr.short(card.get("last_failure_error") or "blocked", 70)
            out.append(f"  ·  Flow {job['project']}  ·  run {job['run_id']}  ·  {card['_stage']}: {why}")
            out.append(f"       ดู: hermes kanban show {card['id']}"
                       + (f"  ·  ยกเลิก: hflow --cancel {job['run_dir']}" if job["run_dir"] else
                          "  (โฟลเดอร์ run ไม่มีแล้ว)"))
    crons = cron_jobs()
    out += ["", "⏰ ตั้งเวลาไว้ (hermes cron)"] + ([f"  {ln}" for ln in crons] or ["  (ไม่มี)"])
    recent = [pr for pr in cr.all_projects() if not pr["running"]][:3]
    if recent:
        out += ["", "✓ จบล่าสุด"]
        for pr in recent:
            out.append(f"  ·  {pr['name']}  ·  {cr.mark(pr['last']['status'])}  ·  {cr.ago(pr['at'])}")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--live", action="store_true", help="redraw every few seconds until Ctrl+C")
    ap.add_argument("--open", action="store_true", help="also open the live view in a Terminal window")
    ap.add_argument("--every", type=float, default=3.0, help="seconds between redraws with --live")
    args = ap.parse_args()
    if args.open:
        script = cr.STATE_DIR / "jobs.command"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(f"#!/bin/zsh\nprintf '\\e]0;Jedi — jobs\\a'\nexec {sys.executable} "
                          f"{Path(__file__).resolve()} --live\n", encoding="utf-8")
        script.chmod(0o755)
        opened = sys.platform == "darwin" and subprocess.run(["open", "-a", "Terminal", str(script)],
                                                             capture_output=True).returncode == 0
        print("เปิดหน้าต่าง Terminal แล้ว (อัปเดตเองทุกไม่กี่วินาที, Ctrl+C = ปิด)\n" if opened
              else "เปิดหน้าต่างไม่ได้ — แสดงผลที่นี่แทน\n")
    if not args.live:
        print(render())
        return 0
    try:
        while True:
            text = render()
            sys.stdout.write("\033[2J\033[H" + text + "\n\n(อัปเดตทุก %gs · Ctrl+C = ออก)" % args.every)
            sys.stdout.flush()
            time.sleep(args.every)
    except KeyboardInterrupt:
        print()
        return 0


if __name__ == "__main__":
    sys.exit(main())
