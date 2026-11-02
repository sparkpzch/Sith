---
name: hermes-flow
description: "Dispatch research, written reports and multi-deliverable non-code tasks to the Hermes Flow team (expander → executor → verifier → summarizer), check or cancel runs, and switch the team's models between local and API. Software work goes to code_run.py instead."
version: 1.0.0
author: pjirawat
platforms: [macos, linux]
metadata:
  hermes:
    tags: [delegation, pipeline, kanban, team, models, workflow]
prerequisites:
  commands: [python3, hermes]
---

# Hermes Flow

A 4-stage team runs big tasks on the Kanban board and writes a verified report:
expander (spec) → executor (does the work) → verifier (checks every acceptance criterion,
sends back up to 3×) → summarizer (`REPORT.md`).

All commands use: `~/Downloads/_Work/Sith/scripts/hflow.py` (written `hflow` below). Call it
directly, without `python3` in front: Hermes asks for approval when an interpreter reads a
heredoc (`python3 x.py <<'BRIEF'`), which blocks unattended dispatch.

## When to dispatch
Formatting: replies render as Markdown in a terminal — never use LaTeX (`$\rightarrow$`);
write → instead.

Dispatch to the team when the request is research that must be gathered and written up,
analysis producing files, a comparison or report, several non-code deliverables at once, or
the user asks for the team ("ให้ทีมทำ", "/flow"). **Software** (build / fix / refactor code)
goes to `~/Downloads/_Work/Sith/scripts/code_run.py` instead — see the persona's "Coding
supervision" (it gives every model a Claude Code-style loop with undo, regression tests and
review). Never build these yourself with write_file. If unsure, dispatch.
Answer quick questions, short drafts, single commands and snippets under ~30 lines
yourself — the pipeline costs minutes.

When the user explicitly asks to hand work to the team ("สั่งงาน", "ให้ทีมทำ", "run flow",
"/flow"), dispatch without second-guessing.

## Step 0 — ask: local or Claude (before any tool call)
Every new dispatch starts with this question, unless the user already chose in this
conversation for this task ("ใช้ local", "ใช้ Claude", "ใช้ frontier", "ใช้ opus", "/flow local").
Your whole reply is the question, then stop and wait:
> งานนี้จะให้ใช้โมเดลไหนครับ
> (a) Local — ทีม Hermes Flow บนโมเดล local (ฟรี ข้อมูลไม่ออกนอกบ้าน ช้ากว่า)
> (b) Claude (frontier) — เก่งและเร็วกว่า ใช้โควตา Claude Pro
- (a) / "local" → **Dispatch** below (Call 1, then Call 2).
- (b) / "Claude" → run `hflow --models`:
  - `hflow --set-key ANTHROPIC` was done (ANTHROPIC_API_KEY exists; Call 2 refuses
    without it) → Call 2 with
    `--model-for expand=ANTHROPIC --model-for execute=ANTHROPIC --model-for summarize=ANTHROPIC`
    added (this run only; skip Call 1). Billed per token — say so once.
  - no Anthropic API key (the usual case) → do not dispatch the team. Hand the task to
    Claude Code through code_run.py as the persona's "Coding supervision" describes (Claude
    Pro quota). For a new project, first create
    `~/Downloads/_Work/Sith/runs/<YYYYmmdd-HHMMSS>-<slug>/` and use it as the workdir; put the
    acceptance criteria in the brief so Claude Code checks its own work.
  Never use the Claude Pro login/OAuth token inside Hermes profiles — it is only for
  Claude Code itself.
Ask once per task: follow-ups, resumes and unblocks of the same run keep the first answer.

## Dispatch — exactly two tool calls, then reply
**Act, don't announce.** Never write "กำลัง dispatch", "จะส่งงานให้ทีม" or a plan of the
stages before the dispatch tool call has actually run. Your reply text comes AFTER the
tool calls. Ending your turn with "dispatching…" and no tool call is a failure — the user
then has to ask again. Apart from Step 0 no confirmation is needed: dispatch is local and
cancellable.

**Call 1 — check the local LLM** (terminal, foreground, ~3 s):
```
~/Downloads/_Work/Sith/scripts/hflow.py --check-local
```
- Exit 0 → go straight to Call 2 in the same turn. Write nothing to the user yet.
- Exit 4 → the Windows PC is off. Do NOT dispatch, do NOT build it yourself, do NOT pick
  for the user. Your whole reply is this question, then stop and wait:
  > local LLM บน Windows ยังไม่เปิดครับ จะให้ทำแบบไหน
  > (a) เปิด llama-server บน Windows แล้วบอกผม — ผมจะเริ่มงานทันที
  > (b) ใช้ API สำหรับงานนี้ (มีค่าใช้จ่าย จบงานแล้วสลับกลับ hybrid อัตโนมัติ)
  - User answers (a) / "เปิดแล้ว" → do Call 1 again, then Call 2.
  - User answers (b) / "ใช้ API" → do Call 2 with `--api-fallback` added. Never add
    `--api-fallback` unless the user chose it in this conversation. Never use `--mode` for
    this — that switch is permanent.
  - If the output says `No API is set up`, leave out (b): only (a) can run this work. Say that
    an API can be added later with `hflow --set-key OPENROUTER`.
- Exit 5 → an API key was rejected (the output names the preset). Do not dispatch; tell the user
  which key to renew (`hflow --set-key <PRESET>`) or offer `hflow --mode local`, then stop.
- Exit 6 (from the dispatch) → nothing started: a file the request reads does not exist
  (`✗ input not found: <path>`). Ask the user for the right path; never invent the data.

**Call 2 — write the brief and dispatch in ONE terminal call** with `background=true` and
`notify_on_complete=true` (the brief goes in through a heredoc — no separate write_file):
```
~/Downloads/_Work/Sith/scripts/hflow.py --pipeline --wait --prompt-file - <<'BRIEF'
# <one-line goal>
## Request
<everything the user asked, in their words + every constraint from this conversation>
## Deliverables
<files/folders to create, where (absolute paths), how the user will run/use them>
## Report language
Thai
BRIEF
```
Workers cannot see this chat, so the brief must stand alone. Keep the line `BRIEF` alone
at the end, unindented.

**Then reply** in 1–2 lines: dispatched, local or Claude, the run directory from the output,
and that you will report when it finishes.

If a background dispatch exits 4 anyway (server went down in between), ask the same (a)/(b)
question. A run that used `--api-fallback` and then got blocked has already switched back:
before `hermes kanban unblock`, run `--check-local`; if it exits 4, tell the user the
remaining stages need the Windows PC (or `hflow --mode api:JEDI --no-jedi` for API now).

**When the completion notification arrives,** read `<run dir>/REPORT.md` and give the user a
   short summary: outcome, deliverables (paths), the **evidence gate verdict** from
   `<run dir>/evidence/GATE.json` (e.g. "PASS 5/5 checks"), anything needing their decision.
   If the process exited with code 2, something needs the user — run `hflow --status <run dir>`:
   - `⛔ no progress` / `sent back N×` / `evidence gate FAIL after N send-backs`: the loop was
     stopped by hflow. Show the failing checks and offer: (1) one more round →
     `hermes kanban unblock <execute card>`, then run `hflow --follow <run dir>` with
     `background=true` and `notify_on_complete=true` (it supervises the rest); (2) accept as is → `hflow --release <run dir>` (report is marked
     ACCEPTED_BY_USER); (3) stop → `hflow --cancel <run dir>`. The user decides.
   - If the stop message lists disputes ("Workers say these locked checks are wrong"), show
     each one with its proposed command and let the user decide: they can amend it with the
     printed `hflow --amend-check <run dir> <AC> "<cmd>"` (you may run it only after the user
     says yes to that exact check), then unblock + `hflow --follow`. Never amend on your own.
   - otherwise a worker blocked with a question: `hermes kanban show <task_id>`, ask it.

## How "done" is decided (evidence gate)
The expander writes `checks.json` (a command per acceptance criterion); hflow locks it, runs
the checks itself in a sandbox at every hand-off and again after the verifier's PASS. The
summarizer only starts if every check passes and REVIEW.md covers every criterion. A PASS
hflow cannot reproduce becomes a fix card. Send-backs are capped at 3 per run by code, and a
run stops early when the same checks fail twice in a row. Verdicts: PASS · UNVERIFIED
(nothing machine-checkable — say so) · ACCEPTED_BY_USER. Never call a run "verified" unless
GATE.json says PASS.

## Check, answer, cancel
- Progress / result of the latest run: `hflow --status` (or `hflow --status <run dir>`).
  The `⋯` line under an active stage says what the worker is doing right now + time left —
  relay it in one short line.
- Live / realtime view ("ดูความคืบหน้าแบบ realtime", "ดูสด", "watch", "ขอดู progress",
  "ถึงไหนแล้ว แบบ live"): run `hflow --watch` (foreground, returns at once). It opens a
  Terminal window on the user's Mac with a live line that updates in place, and prints a
  snapshot. Reply: the window is open + the snapshot's current stage, activity and time
  left. Never run `--watch` in the background or poll it yourself.
- After dispatching, mention once that they can ask you for a live view anytime.
- A stage blocked with a question (`needs_input`): relay the question; after the user
  answers run `hermes kanban comment <task_id> "<answer>"` then `hermes kanban unblock <task_id>`
- Cancel when the user asks: `hflow --cancel <run dir>`

## Models (local ↔ API)
- Show: `hflow --models`
- Switch everything: `hflow --mode local` | `hflow --mode api` | `hflow --mode hybrid`
  (hybrid = executor + verifier on API, rest local). A preset can be named: `--mode api:ANTHROPIC`.
- One role: `hflow --set executor=OPENROUTER` (roles: triage expander executor verifier
  summarizer jedi, or all)
- Cross-model review: the verifier runs on the preset named by `CROSS_VERIFIER` in
  models.env (see `hflow --models` for what it is now) so a different model checks the
  executor's work. `--mode` keeps it in every mode, `local` included — if that preset is an
  API, the work under review goes to it. Off: `hflow --set verifier=<executor's preset>`
  (until the next `--mode`), or empty `CROSS_VERIFIER=` in models.env for good. Back on:
  `hflow --set verifier=<the CROSS_VERIFIER preset>`.
- This run only: add `--model-for execute=OPENROUTER` to the dispatch command (this moves
  the verifier to the same model for that run — it shares the card).
- Follow Sith's own model (what the user picked with `hermes model`): preset `JEDI`, e.g.
  `hflow --mode hybrid:JEDI` or `hflow --set executor=JEDI`. Later `hermes model` changes are
  synced automatically at the next run (`hflow --sync` forces it now).
- Back to local: `hflow --mode local` (team + Sith) or `hflow --mode local --no-jedi` (team
  only, Sith keeps its `hermes model` choice). Check with `hflow --models`; if it warns the
  local server is unreachable, tell the user to start it on the Windows PC.
- Run switches only when the user asks. API mode costs money — mention it once.
- If a switch fails for a missing key, tell the user to run `hflow --set-key <PRESET>`
  in their own terminal.
- Key pasted in chat: allowed **only when Sith runs on a local model** (`hflow --models`
  shows the jedi row as "local"). Store it without putting it on the command line:
  ```
  hflow --set-key <PRESET> --key-stdin <<'KEY'
  <the key>
  KEY
  ```
  The script itself refuses if Sith is not local. Never echo, log, summarize or repeat the
  key. When Sith is on an external API, refuse and point to the terminal command instead.
- Speed check: `hflow --bench` (all usable presets) or `hflow --bench LOCAL OPENROUTER`.
- A Sith model change takes effect in the next chat session; worker changes apply
  to the next stage that starts.
