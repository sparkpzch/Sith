#!/usr/bin/env python3
"""hflow - entry point for the Sith Flow multi-agent pipeline.

    User prompt -> [triage] -> direct answer
                            -> 1 Expand -> 2 Execute <-> 3 Verify (review loop) -> 4 Summarize

Stages run as Hermes Kanban cards assigned to the flow-* profiles; the gateway's
dispatcher spawns each worker. All stages share one run directory as workspace.

Examples:
    hflow "build a CLI that converts csv to json"
    hflow --pipeline --wait "..."           # force pipeline, block until the report is ready
    hflow --direct "what is a MoE model?"   # skip triage, plain one-shot answer
    hflow --triage-only "..."               # show the routing decision only
    hflow --eval-triage evals/triage-cases.json

    hflow --model-for execute=OPENROUTER "..."   # this run only: execute+verify card on an API preset
    hflow --status                          # latest run: stage states (+ REPORT.md when done)
    hflow --check-local                     # is the local LLM up? (exit 4 if a pipeline role can't reach it;
                                            #  a dispatch checks this too and stops before creating cards)

Model switching (applies immediately, no restart):
    hflow --models                          # show role -> model table
    hflow --mode local | api | hybrid       # api/hybrid use DEFAULT_API; or api:ANTHROPIC
    hflow --set executor=OPENROUTER         # one role (roles: triage expander executor verifier summarizer jedi | all)
    hflow --set-key OPENROUTER              # store an API key (interactive terminal only)

Models come from config/models.env (ROLE_TRIAGE + presets). Env overrides:
HFLOW_BASE_URL, HFLOW_MODEL, HFLOW_LLM_KEY, HFLOW_RUNS_DIR. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# Explicit compatibility namespace: existing invocations keep their Kanban behavior;
# callers migrate to `sith-flow ...` or use `hflow flow ...` with identical arguments.
if __name__ == "__main__" and sys.argv[1:2] == ["flow"]:
    import sith_flow
    sys.argv.pop(1)
    raise SystemExit(sith_flow.main())
import flow_gate  # noqa: E402
import flow_models  # noqa: E402

flow_models.load_secrets_into_environ()

ROOT = Path(__file__).resolve().parent.parent
TRIAGE_PROMPT = ROOT / "prompts" / "triage-system.md"
MODELS_ENV = ROOT / "config" / "models.env"
STAGES = ("expand", "execute", "summarize")
STAGE_ROLES = {"expand": ("EXPANDER",), "execute": ("EXECUTOR", "VERIFIER"), "summarize": ("SUMMARIZER",)}
EXIT_LOCAL_DOWN = 4
EXIT_API_KEY = 5      # a remote preset's key is refused (401/403)
EXIT_MISSING_INPUT = 6  # the request reads a file that does not exist
# While present, the team is temporarily on API: {"saved": {ROLE: preset}, "pids": [hflow --wait pids]}
FALLBACK_MARK = ROOT / "config" / ".api-fallback.json"


def load_models_env(path: Path = MODELS_ENV) -> dict[str, str]:
    """Parse the KEY=VALUE file shared with the bash setup scripts."""
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def preset(cfg: dict[str, str], name: str) -> dict[str, str]:
    fields = flow_models.preset_info(cfg, name)
    if name == flow_models.JEDI:  # a ${VAR} api_key reference tells triage which env var to read
        ref = re.fullmatch(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}", fields.get("api_key", ""))
        fields["key_env"] = ref.group(1) if ref else ""
    return fields


MODELS = load_models_env()
_TRIAGE = preset(MODELS, MODELS.get("ROLE_TRIAGE", "LOCAL")) if MODELS else {
    "provider": "custom", "model": "Gemma4", "base_url": "http://auto:8080/v1", "key_env": "HFLOW_LLM_KEY"}

DEFAULT_BASE_URL = os.environ.get("HFLOW_BASE_URL", _TRIAGE["base_url"])
DEFAULT_MODEL = os.environ.get("HFLOW_MODEL", _TRIAGE["model"])
DEFAULT_KEY_ENV = _TRIAGE["key_env"] or "HFLOW_LLM_KEY"
TRIAGE_IS_LOCAL = _TRIAGE["provider"] == "custom"
DEFAULT_RUNS_DIR = Path(os.environ.get("HFLOW_RUNS_DIR", ROOT / "runs"))

STOP_STATUSES = {"blocked", "triage", "archived"}

ROUTE_SCHEMA = {
    "type": "object",
    "properties": {
        "route": {"type": "string", "enum": ["direct", "pipeline"]},
        "reason": {"type": "string"},
    },
    "required": ["route", "reason"],
}


# --------------------------------------------------------------------------- triage
def triage(prompt: str, base_url: str, model: str, api_key: str | None, timeout: int = 30) -> dict:
    """Classify a prompt. Fails safe to 'pipeline' so a router error never degrades quality."""
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": TRIAGE_PROMPT.read_text(encoding="utf-8")},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
        "max_tokens": 256,
        "response_format": {"type": "json_schema", "json_schema": {"name": "route", "schema": ROUTE_SCHEMA}},
    }
    if TRIAGE_IS_LOCAL:  # llama.cpp-only field; strict APIs reject unknown parameters
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    def call(body: dict) -> dict:
        req = urllib.request.Request(
            base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "hermes-flow/1.0",
                     **({"Authorization": f"Bearer {api_key}"} if api_key else {})},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content = json.load(resp)["choices"][0]["message"]["content"]
        match = re.search(r"\{.*\}", content, re.S)  # tolerate prose/code fences around the JSON
        return json.loads(match.group(0) if match else content)

    try:
        try:
            result = call(payload)
        except urllib.error.HTTPError as exc:
            if exc.code != 400:
                raise
            # Provider without json_schema support: retry relying on the prompt's JSON instruction.
            result = call({k: v for k, v in payload.items() if k != "response_format"})
        if result.get("route") not in ("direct", "pipeline"):
            raise ValueError(f"unexpected route: {result!r}")
        return result
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, json.JSONDecodeError) as exc:
        return {"route": "pipeline", "reason": f"triage unavailable, defaulting to pipeline ({exc})"}


# --------------------------------------------------------------------------- kanban
def kanban_create(title: str, assignee: str, body: str, workspace: Path, *, parents: tuple[str, ...] = (),
                  max_runtime: str | None = None, max_retries: int | None = None, idem: str | None = None,
                  model: dict[str, str] | None = None, initial_status: str | None = None) -> str:
    cmd = ["hermes", "kanban", "create", title, "--assignee", assignee, "--body-file", "-",
           "--workspace", f"dir:{workspace}", "--created-by", "hflow", "--json"]
    if initial_status:
        cmd += ["--initial-status", initial_status]
    for parent in parents:
        cmd += ["--parent", parent]
    if model:
        cmd += ["--model", model["model"], "--provider", model["provider"]]
    if max_runtime:
        cmd += ["--max-runtime", max_runtime]
    if max_retries is not None:
        cmd += ["--max-retries", str(max_retries)]
    if idem:
        cmd += ["--idempotency-key", idem]
    proc = subprocess.run(cmd, input=body, text=True, capture_output=True)
    if proc.returncode != 0:
        sys.exit(f"hermes kanban create failed ({assignee}):\n{proc.stderr.strip() or proc.stdout.strip()}")
    return json.loads(proc.stdout)["id"]


def kanban_status(task_id: str) -> tuple[str, str]:
    proc = subprocess.run(["hermes", "kanban", "show", task_id, "--json"], text=True, capture_output=True)
    if proc.returncode != 0:
        return "unknown", proc.stderr.strip()
    data = json.loads(proc.stdout)
    task = data.get("task", data) if isinstance(data, dict) else {}
    return task.get("status", "unknown"), task.get("last_failure_error") or ""


# --------------------------------------------------------------------------- pipeline
def slugify(text: str, limit: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:limit].rstrip("-") or "task"


def short_title(text: str, limit: int = 60) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def parse_model_overrides(items: list[str]) -> dict[str, dict[str, str]]:
    """'execute=OPENROUTER' -> {'execute': preset}. Only API presets: a custom endpoint's
    base_url lives in the profile config and cannot be switched per card."""
    overrides = {}
    for item in items:
        stage, _, name = item.partition("=")
        if stage not in STAGES or not name:
            sys.exit(f"--model-for expects STAGE=PRESET with STAGE in {STAGES}, got {item!r}")
        if name.upper() == flow_models.JEDI:
            sys.exit("--model-for cannot use JEDI (credentials must be copied): use  hflow --set executor=JEDI")
        chosen = preset(MODELS, name)
        if chosen["provider"] == "custom":
            sys.exit(f"--model-for {item}: '{name}' is a custom endpoint; switch it in models.env + setup-profiles.sh")
        if not flow_models.key_ok(name.upper(), chosen):
            sys.exit(f"--model-for {item}: preset {name.upper()} has no API key "
                     f"(run  hflow --set-key {name.upper()}  in a terminal)")
        overrides[stage] = chosen
        if stage == "execute" and MODELS.get("CROSS_VERIFIER"):
            print(f"ℹ --model-for execute sets the whole execute+verify card: the verifier also uses "
                  f"{chosen['model']} on this run (no cross-model review)", file=sys.stderr)
    return overrides


def start_pipeline(prompt: str, runs_dir: Path, overrides: dict[str, dict[str, str]] | None = None) -> dict:
    overrides = overrides or {}
    flow_models.sync_jedi_roles(MODELS, quiet=True)  # follow a `hermes model` change made since last run
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = (runs_dir / f"{run_id}-{slugify(prompt)}").resolve()
    run_dir.mkdir(parents=True, exist_ok=False)
    (run_dir / "REQUEST.md").write_text(prompt + "\n", encoding="utf-8")

    request = f"## User request\n{prompt}\n\n## Shared workspace\n{run_dir}\n"
    tag, head = f"[flow {run_id}]", short_title(prompt)

    expand = kanban_create(
        f"{tag} 1/4 Expand: {head}", "flow-expander",
        request + "\n## Stage\n1/4 Expand - write spec.yaml and checks.json, then complete with the spec as summary.\n",
        run_dir, max_runtime="20m", max_retries=2, idem=f"flow-{run_id}-expand", model=overrides.get("expand"))
    execute = kanban_create(
        f"{tag} 2-3/4 Execute+Verify: {head}", "flow-executor",
        request + EXECUTE_STAGE,
        run_dir, parents=(expand,), max_runtime="3h", max_retries=2, idem=f"flow-{run_id}-execute",
        model=overrides.get("execute"))
    # Starts blocked: hflow's evidence gate releases it only after the checks pass (supervise()).
    summarize = kanban_create(
        f"{tag} 4/4 Summarize: {head}", "flow-summarizer",
        request + "\n## Stage\n4/4 Write REPORT.md from spec.yaml, WORK_NOTES.md, REVIEW.md, "
                  "evidence/GATE.json and the verdict.\n",
        run_dir, parents=(execute,), max_runtime="20m", max_retries=2, idem=f"flow-{run_id}-summarize",
        model=overrides.get("summarize"), initial_status="blocked")

    run = {"run_id": run_id, "run_dir": str(run_dir),
           "cards": {"expand": expand, "execute_verify": execute, "summarize": summarize},
           "overrides": overrides, "gate": new_gate_state(execute)}
    save_run(run)
    return run


# --------------------------------------------------------------------------- evidence gate (code, not LLM)
# Hard cap on send-backs per run, counted by hflow from the board (verifier requests + gate
# failures). The verifier's own "3 rounds" rule is only a backup.
MAX_REJECTIONS = 3
EXECUTE_STAGE = ("\n## Stage\n2/4 Execute the spec from the parent card, then hand off the way "
                 "`flow_gate.py handoff <workspace>` prints: ROUTE: review -> "
                 "kanban_request_review(reviewer=\"flow-verifier\"); ROUTE: complete -> kanban_complete.\n"
                 "3/4 (flow-verifier) Verify every acceptance criterion; PASS -> kanban_complete, "
                 "FAIL -> kanban_request_changes (max 3 rounds, then kanban_block).\n"
                 "hflow runs the locked checks (evidence/checks.lock.json) itself at every hand-off and "
                 "after PASS; results land in evidence/round-N.json and as a card comment.\n")
DRY_RUN = os.environ.get("HFLOW_DRY_RUN") == "1"  # evals: show what would be dispatched, create nothing


def new_gate_state(execute: str) -> dict:
    return {"released": False, "verdict": None, "stopped": "", "round": 0, "checked": {},
            "last_failing": None, "prior_rejections": 0, "extra": 0, "final_checked": [],
            "exec_cards": [execute]}


def save_run(run: dict) -> None:
    (Path(run["run_dir"]) / "run.json").write_text(json.dumps(run, indent=2, ensure_ascii=False) + "\n",
                                                   encoding="utf-8")


def verifier_verdicts(task_id: str) -> dict[str, str]:
    """The structured per-criterion results the verifier passed to kanban_complete, if any."""
    proc = subprocess.run(["hermes", "kanban", "show", task_id, "--json"], text=True, capture_output=True)
    if proc.returncode != 0:
        return {}
    runs = [r for r in json.loads(proc.stdout).get("runs") or [] if r.get("outcome") == "completed"]
    meta = (runs[-1].get("metadata") or {}) if runs else {}
    items = meta.get("criteria") if isinstance(meta, dict) else None
    out = {}
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and re.fullmatch(r"AC\d+", str(item.get("id", ""))):
            out[item["id"]] = "pass" if str(item.get("result", "")).lower() == "pass" else "fail"
    return out


def card_data(task_id: str) -> dict:
    proc = subprocess.run(["hermes", "kanban", "show", task_id, "--json"], text=True, capture_output=True)
    if proc.returncode != 0:
        return {"status": "unknown", "events": [], "verifying": False}
    data = json.loads(proc.stdout)
    task = data.get("task", data)
    claims = [e for e in data.get("events") or [] if e.get("kind") == "claimed"]
    from_review = bool(claims) and (claims[-1].get("payload") or {}).get("source_status") == "review"
    return {"status": task.get("status", "unknown"), "events": [e.get("kind") for e in data.get("events") or []],
            "verifying": task.get("status") == "review" or (task.get("status") == "running" and from_review)}


def board(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["hermes", "kanban", *args], text=True, capture_output=True)


def fix_card(run: dict, gate: dict, number: int) -> str:
    """A follow-up card after a failed final gate (a done card cannot be reopened)."""
    run_dir = Path(run["run_dir"])
    request = (run_dir / "REQUEST.md").read_text(encoding="utf-8")
    failures = "\n".join(f"- {p}" for p in gate["review_problems"]) or ""
    if gate["kind"] == "work":
        detail = flow_gate.format_results(json.loads((run_dir / gate["evidence"]).read_text(encoding="utf-8")))
        title, assignee = "2-3/4 Fix+Verify", "flow-executor"
        stage = (f"\n## Gate failure {number} (hflow ran the locked checks after the verifier's PASS)\n{detail}\n"
                 f"{failures}\nFix exactly these failures; the previous work and notes are in the workspace."
                 + EXECUTE_STAGE)
    else:
        title, assignee = "3/4 Re-verify", "flow-verifier"
        stage = (f"\n## Gate failure {number} — the review is incomplete\n{failures}\n"
                 "## Stage\n3/4 Re-verify: run every acceptance check yourself (see evidence/ for hflow's "
                 "results), write REVIEW.md with one row per criterion id, then kanban_complete with the "
                 "verdict, or kanban_block if a criterion fails.\n")
    tag = f"[flow {run['run_id']}]"
    model = (run.get("overrides") or {}).get("execute")
    card = kanban_create(f"{tag} {title} #{number}: {short_title(task_title(request), 50)}", assignee,
                         f"## User request\n{request}\n\n## Shared workspace\n{run_dir}\n" + stage, run_dir,
                         parents=(run["cards"]["execute_verify"],), max_runtime="3h", max_retries=2,
                         idem=f"flow-{run['run_id']}-fix-{number}", model=model)
    board("link", card, run["cards"]["summarize"])
    return card


def respec_card(run: dict, error: str, defects: dict[str, list[str]] | None = None) -> str:
    """Send the expander back before the executor starts: checks.json unusable, or defective checks."""
    run_dir = Path(run["run_dir"])
    request = (run_dir / "REQUEST.md").read_text(encoding="utf-8")
    lint_cmd = f"python3 {Path(__file__).resolve().parent / 'flow_gate.py'} lint {run_dir}"
    if error:
        what = (f"spec.yaml exists but hflow could not use checks.json ({error}). Write checks.json exactly as "
                "your instructions describe (a JSON list; one runnable command per acceptance criterion of "
                "spec.yaml, same ids)")
    else:
        what = ("hflow found checks in checks.json that fail (or pass) whatever the work does, so they cannot "
                "prove their criterion:\n" + "\n".join(f"  {ac}: {why}" for ac, found in (defects or {}).items()
                                                       for why in found)
                + "\nRewrite only these entries (same ids and criteria). Work out each expected value by hand "
                  "from the user request")
    return kanban_create(
        f"[flow {run['run_id']}] 1b/4 Write checks.json: {short_title(task_title(request), 50)}", "flow-expander",
        f"## User request\n{request}\n\n## Shared workspace\n{run_dir}\n\n## Stage\n1b/4 {what}. Then run "
        f"`{lint_cmd}` until it prints no ✗, then kanban_complete. Do not change spec.yaml.\n",
        run_dir, max_runtime="15m", max_retries=1, idem=f"flow-{run['run_id']}-respec", model=None)


def announce_lock(run: dict, lock: dict, msgs: list[str]) -> None:
    """Tell the executor card (and the user) which locked checks look broken."""
    if lock.get("warnings"):
        note = ("hflow: these locked checks look broken — if one really is wrong, do not work around it; "
                "record it in disputes.json ([{\"id\", \"reason\", \"proposed_check\"}]) for the user:\n"
                + "\n".join(f"  ⚠ {w}" for w in lock["warnings"]))
        board("comment", run["cards"]["execute_verify"], note)
        msgs.extend(f"⚠ {w}" for w in lock["warnings"])


def contested(run_dir: Path, failing: list[str], g: dict) -> list[str]:
    """Failing checks the workers say are themselves wrong. Only the user can change a locked
    check, so another round cannot settle it: stop and ask — once per dispute."""
    disputed = {str(d.get("id")) for d in flow_gate.disputes(run_dir)}
    if not failing or not set(failing) <= disputed or set(failing) <= set(g.get("disputes_shown", [])):
        return []
    g["disputes_shown"] = sorted(set(g.get("disputes_shown", [])) | set(failing))
    return failing


def dispute_reason(run_dir: Path, ids: list[str], done: bool = False) -> str:
    then = (f"re-check with `python3 {ROOT / 'scripts' / 'flow_gate.py'} check {run_dir}`, then "
            f"`hflow --release {run_dir}`" if done else "then unblock")
    keep = "" if done else ", or unblock to let the team keep trying"
    return (f"check dispute: the workers say the failing locked check(s) {', '.join(ids)} are wrong, not the work. "
            f"Only you can change a locked check: fix it with `hflow --amend-check {run_dir} <AC> '<command>'` and "
            f"{then}; accept the work as is with `hflow --release {run_dir}`{keep}.")


def supervise(run: dict) -> list[str]:
    """One step of the evidence gate. Idempotent; called from every --wait poll and --status.
    Returns milestone lines to show. Board changes it may make:
      - lock checks.json when expand finishes
      - run the checks at each review hand-off (comment on the card)
      - block the card on no progress or when the send-back cap is reached
      - after PASS: release the summarizer, or open a fix card"""
    g, run_dir, msgs = run["gate"], Path(run["run_dir"]), []
    if g["released"]:
        return msgs
    card = run["cards"]["execute_verify"]
    info = card_data(card)
    if g["stopped"]:
        if g.get("stop_pending"):
            if info["status"] == "blocked" or stop_card(card, g, g["stopped"].splitlines()[0], info):
                g["stop_pending"] = False
                msgs.append("⛔ stop confirmed: card blocked")
            save_run(run)
            return msgs
        if info["status"] in ("ready", "running", "review"):
            if info["events"].count("unblocked") > g.get("unblocks_at_stop", 0):
                # the user unblocked it: one more round allowed
                g["stopped"], g["extra"] = "", g["extra"] + 1
                msgs.append(f"↺ continuing after your unblock (send-back cap now {MAX_REJECTIONS + g['extra']})")
            else:
                # a worker that was still alive moved the card on after the stop: stop it again
                stop_card(card, g, "still stopped: " + g["stopped"].splitlines()[0], info)
                msgs.append("⛔ a worker moved the stopped card on its own — reclaimed and blocked again")
            save_run(run)
        return msgs
    if flow_gate.locked(run_dir) is None:
        if kanban_status(run["cards"]["expand"])[0] != "done":
            return msgs
        lock = flow_gate.lock_checks(run_dir)
        auto = sum(1 for c in lock["criteria"] if c["check"])
        msgs.append(f"🔒 checks locked: {len(lock['criteria'])} criteria, {auto} run by hflow"
                    + (f"  ⚠ {lock['error']}" if lock["error"] else ""))
        announce_lock(run, lock, msgs)
        defects = lock.get("defects") or {}
        if (lock["error"] or defects) and info["status"] in ("ready", "todo") and not g.get("respec"):
            # No usable checks.json, or checks that cannot prove anything: before the executor
            # starts, send the expander back. A dependency link parks the execute card in todo
            # until the new card is done.
            g["respec"] = respec_card(run, lock["error"], defects)
            board("link", g["respec"], card)
            what = f"no usable checks.json ({lock['error']})" if lock["error"] else \
                f"defective checks {', '.join(defects)}"
            msgs.append(f"↩ {what} → expander asked to fix checks.json ({g['respec']}); the executor waits")
            save_run(run)
            return msgs

    if g.get("respec") and not g.get("respec_done"):
        status = kanban_status(g["respec"])[0]
        if status != "done":
            return msgs
        g["respec_done"] = True
        lock = flow_gate.relock_checks(run_dir)
        auto = sum(1 for c in lock["criteria"] if c["check"])
        msgs.append(f"🔒 checks re-locked: {len(lock['criteria'])} criteria, {auto} run by hflow"
                    + (f"  ⚠ {lock['error']} — continuing; the result can only be UNVERIFIED" if lock["error"] else "")
                    + (f"  ⚠ still defective: {', '.join(lock['defects'])} — judged by the verifier"
                       if lock.get("defects") else ""))
        announce_lock(run, lock, msgs)

    rejections = g["prior_rejections"] + info["events"].count("changes_requested")
    limit = MAX_REJECTIONS + g["extra"]

    reviews = info["events"].count("review_requested")
    if reviews > g["checked"].get(card, 0):
        g["checked"][card] = reviews
        g["round"] += 1
        summary = flow_gate.run_checks(run_dir, f"round-{g['round']}")
        board("comment", card, flow_gate.format_results(summary))
        msgs.append(f"🔎 round {g['round']}: hflow checks {summary['passed']}/{summary['automated']} pass"
                    + (f" · failing {', '.join(summary['failing'])}" if summary["failing"] else ""))
        disputed = contested(run_dir, summary["failing"], g) if info["status"] != "done" else []
        if disputed:
            reason = stop_reason(run_dir, dispute_reason(run_dir, disputed), summary)
            stop_card(card, g, reason, info)
            g["stopped"] = reason
            msgs.append(f"⛔ {reason}")
        elif summary["failing"] and summary["failing"] == g["last_failing"] and info["status"] != "done":
            reason = (f"no progress: {', '.join(summary['failing'])} failed in two hand-offs in a row "
                      f"(see evidence/round-{g['round']}.json). If the work already does what the request "
                      "asks, the check itself may be wrong (see what the command printed). "
                      "Unblock to allow one more round.")
            reason = stop_reason(run_dir, reason, summary)
            stop_card(card, g, reason, info)
            g["stopped"] = reason
            msgs.append(f"⛔ {reason}")
        g["last_failing"] = summary["failing"]

    if not g["stopped"] and info["status"] == "blocked" and (ids := sorted(
            {str(d.get("id")) for d in flow_gate.disputes(run_dir)} - set(g.get("disputes_shown", [])))):
        # a worker stopped on a check it says is wrong: give the user the dispute and the evidence
        last = run_dir / "evidence" / f"round-{g['round']}.json"
        summary = json.loads(last.read_text(encoding="utf-8")) if g["round"] and last.exists() else None
        g["stopped"] = stop_reason(run_dir, dispute_reason(run_dir, ids), summary)
        g["disputes_shown"] = sorted(set(g.get("disputes_shown", [])) | set(ids))
        g["unblocks_at_stop"], g["stop_pending"] = info["events"].count("unblocked"), False
        msgs.append(f"⛔ {g['stopped']}")

    if not g["stopped"] and info["status"] in ("ready", "running") and not info["verifying"] \
            and rejections >= limit:
        reason = stop_reason(run_dir, f"sent back {rejections}× (cap {limit}); stopping the loop. "
                                      "Unblock to allow one more round.")
        stop_card(card, g, reason, info)
        g["stopped"] = reason
        msgs.append(f"⛔ {reason}")

    if not g["stopped"] and info["status"] == "done" and card not in g["final_checked"]:
        g["final_checked"].append(card)
        gate = flow_gate.final_gate(run_dir, f"final-{len(g['final_checked'])}", verifier_verdicts(card))
        g["verdict"] = gate["verdict"]
        if gate["verdict"] in ("PASS", "UNVERIFIED"):
            # A blocked card can be completed directly, so no summarizer can claim it first.
            fast = gate["verdict"] == "PASS" and not gate["judged_by_hand"] and flow_gate.fast_path_enabled()
            if not (fast and board("complete", run["cards"]["summarize"], "--result", "report written by hflow",
                                   "--summary", flow_gate.write_fast_report(run_dir, gate)).returncode == 0):
                board("unblock", run["cards"]["summarize"], "--reason", f"evidence gate: {gate['verdict']}")
            g["released"] = True
            msgs.append(f"✅ evidence gate {gate['verdict']}: checks {gate['checks']}"
                        + ("  (nothing machine-checkable — report will say so)" if gate["verdict"] == "UNVERIFIED"
                           else ""))
        elif gate["kind"] == "work" and (disputed := contested(run_dir, gate["failing"], g)):
            # the verifier said PASS, the checks disagree, and the workers say the checks are wrong
            summary = json.loads((run_dir / gate["evidence"]).read_text(encoding="utf-8"))
            g["stopped"] = stop_reason(run_dir, dispute_reason(run_dir, disputed, done=True), summary)
            msgs.append(f"⛔ {g['stopped']}")
        elif rejections + 1 >= limit:
            g["stopped"] = stop_reason(run_dir, f"evidence gate FAIL after {rejections + 1} send-backs: "
                                                f"{', '.join(gate['failing'] + gate['review_problems'])}")
            msgs.append(f"⛔ {g['stopped']}  → accept anyway: hflow --release {run_dir}")
        else:
            g["prior_rejections"] = rejections + 1
            new = fix_card(run, gate, len(g["exec_cards"]))
            g["exec_cards"].append(new)
            run["cards"]["execute_verify"] = new
            what = ", ".join(gate["failing"]) or "; ".join(gate["review_problems"])
            msgs.append(f"✗ evidence gate FAIL (verifier said PASS): {what} → {'fix' if gate['kind'] == 'work' else 're-verify'}"
                        f" card {new}")
    save_run(run)
    return msgs


def stop_reason(run_dir: Path, reason: str, summary: dict | None = None) -> str:
    """The reason a run stopped, with what the user needs to decide: each failing check next to
    what the command under test printed, and the workers' disputes."""
    lines = [reason]
    for r in (summary or {}).get("results", []):
        if r["result"] in ("fail", "refused"):
            lines.append(f"  ✗ {r['id']} `{r['check'][:140]}`")
            lines.extend(f"      printed (exit {p['exit']}): {json.dumps(p['output'].strip()[-160:], ensure_ascii=False)}"
                         for p in r.get("printed", []))
    extra = flow_gate.format_disputes(run_dir)
    return "\n".join(lines) + (f"\n{extra}" if extra else "")


def stop_card(card: str, g: dict, reason: str, info: dict) -> bool:
    """Block a card and confirm it. Blocking a running card closes its run, so a live worker
    can no longer move it on (no reclaim: reclaiming a review run puts the card back in
    'review', which cannot be blocked). A card waiting unclaimed in 'review' cannot be blocked
    either; then the stop stays pending and is retried on every tick until it holds."""
    ok = board("block", card, "--kind", "needs_input", reason).returncode == 0
    g["unblocks_at_stop"] = info["events"].count("unblocked")
    g["stop_pending"] = not ok
    return ok


def release_run(run_dir: Path) -> int:
    """The user accepts the work despite a failed gate: let the summarizer run."""
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    g = run["gate"]
    board("unblock", run["cards"]["summarize"], "--reason", "released by the user despite the evidence gate")
    g.update(released=True, stopped="", verdict=f"ACCEPTED_BY_USER (gate: {g.get('verdict')})")
    gate_file = run_dir / "evidence" / "GATE.json"
    data = json.loads(gate_file.read_text(encoding="utf-8")) if gate_file.exists() else {}
    data["verdict"] = g["verdict"]
    gate_file.parent.mkdir(exist_ok=True)
    gate_file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    save_run(run)
    print(f"✓ summarizer released; the report will be marked {g['verdict']}")
    return 0


def fmt_secs(secs: float) -> str:
    secs = int(secs)
    return f"{secs // 3600}h {secs % 3600 // 60:02d}m" if secs >= 3600 else \
        f"{secs // 60}m {secs % 60:02d}s" if secs >= 60 else f"{secs}s"


def fmt_eta(secs: float) -> str:
    return f"~{max(1, round(secs / 60))}m" if secs >= 60 else "<1m"


# Card status -> (label, icon) for `--status`. The execute card goes to 'review' while flow-verifier checks it.
STAGE_LABEL = {"expand": "1/4 Expand", "execute_verify": "2/4 Execute", "summarize": "4/4 Summarize"}
STATUS_SHOWN = {"ready": ("queued", "·"), "running": ("working", "▶"), "review": ("verifying", "🔍"),
                "done": ("done", "✓"), "blocked": ("needs input", "⚠"), "triage": ("needs input", "⚠"),
                "archived": ("archived", "✗")}

# ------------------------------------------------------------- live progress (wait_for)
PHASE_LABEL = {"expand": "1/4 Expand", "execute": "2/4 Execute", "verify": "3/4 Verify", "summarize": "4/4 Summarize"}
PHASE_ORDER = ("expand", "execute", "verify", "summarize")
DEFAULT_PHASE_SECS = {"expand": 150, "execute": 900, "verify": 300, "summarize": 90}  # until history exists
TIMES_FILE = DEFAULT_RUNS_DIR / ".stage-times.json"
ACTIVITY_EVERY = 4          # seconds between worker-log reads
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

TOOL_RE = re.compile(r"┊\s*\S+\s+(\$|[a-z_]+)\s+(.*?)\s+\d+(?:\.\d+)?s(?:\s|$)")
PREP_RE = re.compile(r"┊\s*\S+\s+preparing\s+([a-z_]+)")
PREP_WORDS = {"write_file": "Writing a file", "patch": "Editing code", "terminal": "Running a command",
              "read_file": "Reading files", "search_files": "Searching the code", "skill_view": "Loading a skill"}
TEST_CMD_RE = re.compile(r"http\.server|pytest|unittest|npm (run )?test|node\b|playwright|curl|--check|lint|py_compile")


def load_times() -> dict[str, list[float]]:
    try:
        return json.loads(TIMES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def record_time(times: dict[str, list[float]], phase: str, secs: float) -> None:
    times[phase] = (times.get(phase, []) + [round(secs)])[-8:]
    try:
        TIMES_FILE.write_text(json.dumps(times) + "\n", encoding="utf-8")
    except OSError:
        pass


def typical(times: dict[str, list[float]], phase: str) -> float:
    vals = sorted(times.get(phase) or [])
    return vals[len(vals) // 2] if vals else DEFAULT_PHASE_SECS[phase]


def card_info(task_id: str) -> dict:
    """Status plus what the plain status hides: verifier at work, attempt number, last crash."""
    proc = subprocess.run(["hermes", "kanban", "show", task_id, "--json"], text=True, capture_output=True)
    if proc.returncode != 0:
        return {"status": "unknown", "err": proc.stderr.strip(), "verifying": False, "attempt": 0, "crashes": 0}
    data = json.loads(proc.stdout)
    task, runs = data.get("task", data), data.get("runs") or []
    claims = [e for e in data.get("events") or [] if e.get("kind") == "claimed"]
    last_claim = (claims[-1].get("payload") or {}) if claims else {}
    crashed = [r for r in runs if r.get("outcome") in ("crashed", "timed_out", "spawn_failed")]
    msg = (crashed[-1].get("error") or "") if crashed else ""
    if "max output tokens" in msg or "output-token limit" in msg:
        msg = "model ran out of output tokens while thinking"
    return {"status": task.get("status", "unknown"), "err": task.get("last_failure_error") or "",
            "verifying": task.get("status") == "review" or (
                task.get("status") == "running" and last_claim.get("source_status") == "review"),
            "attempt": len(runs), "crashes": len(crashed), "crash_msg": short_title(msg, 70),
            "run_started": (runs[-1].get("started_at") if runs else None) or time.time()}


def describe_tool(name: str, arg: str) -> str:
    base = Path(arg.split()[0]).name if arg else ""
    if name in ("write", "write_file"):
        return f"Writing {base}"
    if name in ("patch", "edit"):
        return f"Editing {base}"
    if name in ("read", "read_file"):
        return f"Reading {base}"
    if name == "$":
        if "BLOCKED" in arg:
            return "A command was blocked — trying another way"
        return f"Testing: {short_title(arg, 40)}" if TEST_CMD_RE.search(arg) else f"Running: {short_title(arg, 40)}"
    if name in ("search", "grep", "search_files"):
        return "Searching the code"
    if name == "skill":
        return f"Loading skill {base}"
    if name.startswith("kanban"):
        return "Updating the task board"
    return short_title(f"{name} {arg}", 50)


def worker_activity(task_id: str) -> str | None:
    """One short line on what the worker is doing, from the tail of its log: its own latest
    one-line narration, or the latest tool call. No extra model call — free and instant."""
    proc = subprocess.run(["hermes", "kanban", "log", "--tail", "8000", task_id], text=True, capture_output=True)
    if proc.returncode != 0 or not proc.stdout:
        return None
    lines, said, event = proc.stdout.splitlines(), None, None
    for i, line in enumerate(lines):
        if "╭─" in line and "Hermes" in line:
            text = next((l.strip(" │\t") for l in lines[i + 1:i + 4] if l.strip(" │\t")), "")
            if text:
                said = re.split(r"(?<=[.!?:])\s", text)[0].rstrip(":")
                event = ("say", said)
        elif m := TOOL_RE.search(line):
            event = ("tool", describe_tool(m.group(1), m.group(2)))
        elif m := PREP_RE.search(line):
            event = ("prep", PREP_WORDS.get(m.group(1), f"Using {m.group(1)}"))
    if not event:
        return None
    if event[0] == "prep" and said:  # "preparing patch…" says less than the narration right before it
        return f"{short_title(said, 45)} → {event[1].lower()}"
    return short_title(event[1], 60)


class LiveLine:
    """Terminal: permanent lines above one live line redrawn in place (spinner, activity, ETA).
    Pipe/log (e.g. a Hermes background process): milestones only - a log can't redraw, so
    in-progress lines would pile up; watch live from a terminal with `hflow --watch`."""

    def __init__(self) -> None:
        self.tty = sys.stdout.isatty()
        self.drawn = False

    def line(self, text: str) -> None:
        self.clear()
        print(text, flush=True)

    def clear(self) -> None:
        if self.tty and self.drawn:
            sys.stdout.write("\r\033[K")
            self.drawn = False

    def live(self, tick: int, label: str, activity: str, tail: str) -> None:
        if self.tty:
            width = max(40, shutil.get_terminal_size((100, 20)).columns - 1)
            text = f"  {SPINNER[tick % len(SPINNER)]} {label:<14} {activity}  {tail}"
            sys.stdout.write("\r\033[K" + text[:width])
            sys.stdout.flush()
            self.drawn = True


def wait_for(run: dict, poll: int, timeout: int) -> int:
    cards, ui, times = run["cards"], LiveLine(), load_times()
    if "gate" not in run:  # started before the evidence gate existed: nothing to supervise
        run["gate"] = dict(new_gate_state(cards["execute_verify"]), released=True, verdict="n/a")
    began = time.monotonic()
    first = True
    deadline = began + timeout
    seen: dict[str, tuple[str, str]] = {}   # card -> (status, phase)
    crashes: dict[str, int] = {}
    started: dict[str, float] = {}          # phase -> wall-clock start of its current segment
    current: tuple[str, str] | None = None  # (card, phase) being worked on
    activity, rounds, tick = "starting…", 1, 0
    next_poll = next_activity = 0.0
    print("", flush=True)

    def finish(phase: str, text: str) -> None:
        if phase not in started:  # finished before we started watching: no duration to show or learn from
            ui.line(f"  {'':8}  {PHASE_LABEL[phase]:<16}  {text}")
            return
        took = time.time() - started.pop(phase)
        record_time(times, phase, took)
        ui.line(f"  {datetime.now():%H:%M:%S}  {PHASE_LABEL[phase]:<16}  {text}  ({fmt_secs(took)})")

    while time.monotonic() < deadline:
        now = time.monotonic()
        if now >= next_poll:
            next_poll = now + min(poll, 5)
            for msg in supervise(run):
                ui.line(f"  {datetime.now():%H:%M:%S}  {'Evidence gate':<16}  {msg}")
            if run["gate"]["stopped"] and not run["gate"].get("stop_pending"):
                ui.line(f"\n⚠ needs your decision: {run['gate']['stopped']}\n"
                        f"  allow one more round: hermes kanban unblock {cards['execute_verify']}  "
                        f"· accept as is: hflow --release {run['run_dir']}  · stop: hflow --cancel {run['run_dir']}")
                return 2
            for card, task_id in cards.items():
                info = card_info(task_id)
                status = info["status"]
                phase = {"expand": "expand", "summarize": "summarize"}.get(
                    card, "verify" if info["verifying"] or status == "done" else "execute")
                prev_status, prev_phase = seen.get(card, ("", ""))
                if info["crashes"] > crashes.get(card, 0):
                    crashes[card] = info["crashes"]
                    ui.line(f"  {datetime.now():%H:%M:%S}  {PHASE_LABEL[phase]:<16}  ⚠ attempt {info['crashes']} crashed:"
                            f" {info['crash_msg']}")
                active = status in ("running", "review")
                was_active = prev_status in ("running", "review")
                if card == "execute_verify" and was_active and prev_phase != phase:
                    if prev_phase == "execute":
                        finish("execute", "✓ done")
                    elif phase == "execute":
                        rounds += 1
                        finish("verify", f"↻ sent back for fixes → round {rounds}")
                if status == "done" and prev_status != "done" and (card != "execute_verify" or phase == "verify"):
                    finish(phase, ("✓ passed" if phase in started else "skipped: code checks only")
                           if phase == "verify" else "✓ done")
                    current = None
                if active and (not was_active or prev_phase != phase):
                    started[phase] = info["run_started"] if first or not was_active else time.time()
                    current, activity, next_activity = (card, phase), "starting…", 0.0
                if status in STOP_STATUSES and not (card == "summarize" and not run["gate"]["released"]):
                    ui.line(f"\n⚠ {PHASE_LABEL[phase]} needs attention → hermes kanban show {task_id}"
                            + (f"\n  {info['err']}" if info["err"] else ""))
                    return 2
                seen[card] = (status, phase)
            first = False
            if seen.get("summarize", ("",))[0] == "done":
                report = Path(run["run_dir"]) / "REPORT.md"
                ui.line(f"\n✓ finished in {fmt_secs(time.monotonic() - began)} · evidence gate: "
                        f"{run['gate']['verdict']}\n")
                print(f"── REPORT.md {'─' * 50}\n" + report.read_text(encoding="utf-8") if report.exists()
                      else f"(REPORT.md missing - see hermes kanban show {cards['summarize']})")
                return 0

        if current:
            card, phase = current
            if now >= next_activity:
                activity = worker_activity(cards[card]) or activity
                next_activity = time.monotonic() + ACTIVITY_EVERY
            elapsed = time.time() - started.get(phase, time.time())
            left = typical(times, phase) - elapsed
            later = sum(typical(times, p) for p in PHASE_ORDER[PHASE_ORDER.index(phase) + 1:])
            eta = (f"{fmt_eta(left)} left" if left > 0 else "longer than usual") + f" · all {fmt_eta(max(left, 0) + later)}"
            ui.live(tick, PHASE_LABEL[phase], activity, f"{fmt_secs(elapsed)} · {eta}")
        else:
            queued = next((c for c in cards if seen.get(c, ("",))[0] == "ready"), None)
            if queued:
                ui.live(tick, STAGE_LABEL[queued], "waiting for a free worker…", fmt_secs(now - began))
        tick += 1
        time.sleep(0.1 if ui.tty else 1)
    ui.line(f"\n⏱ stopped watching after {fmt_secs(timeout)}; the run keeps going → hflow --status")
    return 3


def cancel_run(run_dir: Path) -> int:
    """Stop a run: block every unfinished card. Blocking a running card closes its run, so the
    worker cannot move it on (reclaiming first would put a review run back in unblockable
    'review'). A card waiting unclaimed in 'review' is retried until a verifier claims it.
    Cards still in 'todo' stay gated behind a blocked parent, so they never start."""
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    if "gate" in run:
        run["gate"]["stopped"] = "cancelled via hflow --cancel"
        save_run(run)
    for stage, task_id in run["cards"].items():
        status, _ = kanban_status(task_id)
        for _ in range(12):                      # ~1 min for an unclaimed review to be claimed
            if status not in ("running", "ready", "review"):
                break
            if board("block", task_id, "--", "cancelled via hflow --cancel").returncode == 0:
                status = "blocked"
                break
            time.sleep(5)
            status, _ = kanban_status(task_id)
        else:
            status = f"{status} (could not block — run hflow --cancel again)"
        print(f"  {stage:<15} {task_id}  {status}")
    print("Resume later with: hermes kanban unblock <task_id>")
    return 0


def latest_run(runs_dir: Path) -> Path | None:
    runs = sorted((d for d in runs_dir.glob("*") if (d / "run.json").exists()), key=lambda d: d.name)
    return runs[-1] if runs else None


def now_line(stage: str, task_id: str) -> tuple[str, str]:
    """What an active card is doing right now + elapsed + ETA - the live line as one snapshot."""
    info, times = card_info(task_id), load_times()
    phase = {"expand": "expand", "summarize": "summarize"}.get(stage, "verify" if info["verifying"] else "execute")
    elapsed = time.time() - info["run_started"]
    left = typical(times, phase) - elapsed
    later = sum(typical(times, p) for p in PHASE_ORDER[PHASE_ORDER.index(phase) + 1:])
    eta = (f"{fmt_eta(left)} left" if left > 0 else "longer than usual") + f" · all {fmt_eta(max(left, 0) + later)}"
    return PHASE_LABEL[phase], f"{worker_activity(task_id) or 'starting…'}  ({fmt_secs(elapsed)} · {eta})"


def open_watch_window(run_dir: Path) -> bool:
    """Called from a non-terminal (e.g. Sith): open a Terminal window on this Mac running `--watch`."""
    if sys.platform != "darwin" or not shutil.which("open"):
        return False
    script = run_dir / ".watch.command"
    script.write_text(f"#!/bin/zsh\nclear\nexec python3 {shlex.quote(str(Path(__file__).resolve()))}"
                      f" --watch {shlex.quote(str(run_dir))}\n", encoding="utf-8")
    script.chmod(0o755)
    return subprocess.run(["open", "-a", "Terminal", str(script)], capture_output=True).returncode == 0


def show_status(run_dir: Path | None, runs_dir: Path) -> int:
    run_dir = run_dir or latest_run(runs_dir)
    if not run_dir or not (run_dir / "run.json").exists():
        print("no runs yet")
        return 1
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    print(f"Sith Flow · {task_title((run_dir / 'REQUEST.md').read_text(encoding='utf-8'))}")
    print(f"  run     {run_dir}")
    gated = "gate" in run  # runs started before the evidence gate existed have none
    if gated:
        for msg in supervise(run):
            print(f"  gate    {msg}")
        g = run["gate"]
        print(f"  gate    {g['verdict'] or 'pending'} · round {g['round']} · send-backs "
              f"{g['prior_rejections']}/{MAX_REJECTIONS + g['extra']}" + (f"\n  ⛔ {g['stopped']}" if g["stopped"] else ""))
    print()
    states = {}
    for stage, task_id in run["cards"].items():
        states[stage], err = kanban_status(task_id)
        label, now = STAGE_LABEL[stage], None
        if states[stage] in ("running", "review"):
            label, now = now_line(stage, task_id)
        word, icon = STATUS_SHOWN.get(states[stage], ("waiting", "·") if states[stage] == "todo" else (states[stage], "?"))
        if gated and stage == "summarize" and not run["gate"]["released"] and states[stage] == "blocked":
            word, icon = "gate wait", "·"
            states[stage] = "todo"
        if label == "3/4 Verify":
            word, icon = STATUS_SHOWN["review"]
        print(f"  {label:<16}  {icon} {word:<12} {task_id}" + (f"  ({err})" if err else ""))
        if now:
            print(f"  {'':16}  ⋯ {now}")
    report = run_dir / "REPORT.md"
    if states.get("summarize") == "done" and report.exists():
        print("\n" + report.read_text(encoding="utf-8"))
    elif any(s in STOP_STATUSES for s in states.values()):
        print("\n⚠ a stage needs attention: hermes kanban show <task_id>")
    return 0


def jedi_on_api() -> bool:
    """--api-fallback borrows Sith's model; useless when that is the same local server."""
    info = flow_models.jedi_model()
    url = info.get("base_url") or ""
    return info.get("provider") not in ("custom", "lmstudio", "") or bool(url) and not flow_models.is_local_url(url)


def check_local(overrides: dict[str, dict[str, str]] | None = None, report: bool = True) -> int:
    """Exit EXIT_LOCAL_DOWN when a pipeline stage would run on a local server that is down,
    so the caller (Sith) can ask the user whether to switch to API instead of failing mid-run."""
    roles = tuple(r for stage, rs in STAGE_ROLES.items() if stage not in (overrides or {}) for r in rs)
    rejected = flow_models.api_roles_rejected(MODELS, roles)
    for preset in sorted(set(rejected.values())):
        names = ", ".join(r.lower() for r, p in rejected.items() if p == preset)
        print(f"✗ API key for {preset} was rejected (HTTP 401/403; used by: {names}) — "
              f"renew it with `hflow --set-key {preset}` or move the roles: hflow --mode local")
    if rejected:
        return EXIT_API_KEY
    down = flow_models.local_roles_down(MODELS, roles)
    if not down:
        if report:
            print("✓ local LLM: every pipeline role can reach its model")
        return 0
    if not report:
        return EXIT_LOCAL_DOWN
    for url in sorted(set(down.values())):
        names = ", ".join(r.lower() for r, u in down.items() if u == url)
        print(f"✗ local LLM not reachable: {url}  (used by: {names})")
    if not jedi_on_api():
        print("  Start llama-server on the Windows PC. No API is set up to run on instead "
              "(add one: hflow --set-key OPENROUTER, then hflow --mode api:OPENROUTER).")
        return EXIT_LOCAL_DOWN
    print("  Start llama-server on the Windows PC, or run on API:\n"
          "    this task only:  add --wait --api-fallback to the dispatch (switches back when it ends)\n"
          "    until changed:   hflow --mode api:JEDI --no-jedi   (back: hflow --mode hybrid:JEDI --no-jedi)")
    return EXIT_LOCAL_DOWN


INPUT_PATH = re.compile(r"(?<![\w/~])(~?/[^\s`'\"<>|,;()]+)")
READS = re.compile(r"\b(read|reads|reading|open|load|analy[sz]e|parse|process|import|using|use|from|based on)\b"
                   r"|อ่าน|จาก|ใช้ไฟล์|วิเคราะห์", re.I)


def missing_inputs(prompt: str) -> list[str]:
    """Absolute paths the request reads from (read/from/analyse … right before them) that do not
    exist. Starting the team anyway makes it guess or invent the data, so hflow stops and asks."""
    missing = []
    for m in INPUT_PATH.finditer(prompt):
        path = m.group(1).rstrip(".:!?")
        if not READS.search(prompt[max(0, m.start() - 40):m.start()]) or Path(path).expanduser().exists():
            continue
        # a path with spaces ("…/Greek Architecture/x.blend") is cut at the first one: try it longer
        rest = prompt[m.end():].split("\n", 1)[0].split()
        if not any(Path(" ".join([path, *rest[:n]]).rstrip(".:!?")).expanduser().exists()
                   for n in range(1, min(len(rest), 6) + 1)):
            missing.append(path)
    return list(dict.fromkeys(missing))


def task_title(prompt: str) -> str:
    """First line of the brief without Markdown/boilerplate: '# Task Brief: X' -> 'X'."""
    line = next((l for l in prompt.splitlines() if l.strip()), prompt)
    line = re.sub(r"^\s*#+\s*", "", line)
    line = re.sub(r"^(task\s*brief|brief|task)\s*[:\-–]\s*", "", line, flags=re.I)
    return short_title(line, 70)


def models_summary(overrides: dict[str, dict[str, str]] | None = None) -> str:
    """'hybrid · local: expander, summarizer · API: executor, verifier' for this run."""
    where: dict[str, list[str]] = {"local": [], "API": []}
    for stage, roles in STAGE_ROLES.items():
        for role in roles:
            if stage in (overrides or {}):
                info = overrides[stage]
            else:
                info = flow_models.preset_info(MODELS, MODELS.get(f"ROLE_{role}", "LOCAL"))
            local = info["provider"] == "custom" and flow_models.is_local_url(info.get("base_url", ""))
            where["local" if local else "API"].append(role.lower())
    mode = "hybrid" if where["local"] and where["API"] else "local" if where["local"] else "API"
    return " · ".join([mode] + [f"{k}: {', '.join(v)}" for k, v in where.items() if v and mode == "hybrid"])


# --------------------------------------------------------------------------- temporary API fallback
def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _write_mark(mark: dict) -> None:
    FALLBACK_MARK.write_text(json.dumps(mark, indent=2) + "\n", encoding="utf-8")


def fallback_start() -> int:
    """Put every worker role on Sith's API model for the runs that are waiting; the previous
    roles come back when the last of them finishes (see fallback_release)."""
    global MODELS
    if not jedi_on_api():
        print("NO_API: --api-fallback needs Sith on an API model, but Sith runs on the local server too "
              "— start llama-server on the Windows PC", flush=True)
        return EXIT_LOCAL_DOWN
    saved = {r: MODELS.get(f"ROLE_{r}", "LOCAL") for r in flow_models.ROLES if r != "JEDI"}
    code = flow_models.apply(flow_models.plan_mode("api:JEDI", MODELS, include_jedi=False), quiet=True)
    if code == 0:
        print(f"  models  API · {flow_models.jedi_model()['model']}  "
              "(local LLM offline — this run only, switches back when it ends)", flush=True)
        _write_mark({"saved": saved, "pids": [os.getpid()]})
        MODELS = load_models_env()
    return code


def fallback_join() -> bool:
    """A run dispatched while a fallback is active also uses API; keep the fallback until it ends."""
    if not FALLBACK_MARK.exists():
        return False
    mark = json.loads(FALLBACK_MARK.read_text(encoding="utf-8"))
    mark["pids"].append(os.getpid())
    _write_mark(mark)
    return True


def fallback_release(pid: int | None = None) -> None:
    """Drop `pid` (and dead pids); restore the saved roles once no fallback run is left."""
    if not FALLBACK_MARK.exists():
        return
    mark = json.loads(FALLBACK_MARK.read_text(encoding="utf-8"))
    mark["pids"] = [p for p in mark["pids"] if p != pid and _alive(p)]
    if mark["pids"]:
        _write_mark(mark)
        return
    if flow_models.apply(mark["saved"], quiet=True) == 0:
        FALLBACK_MARK.unlink()
        print("↺ team is back on its usual models (API fallback ended)", flush=True)


# --------------------------------------------------------------------------- eval
def eval_triage(path: Path, base_url: str, model: str, api_key: str | None) -> int:
    cases = json.loads(path.read_text(encoding="utf-8"))
    correct, costly = 0, 0
    for case in cases:
        got = triage(case["prompt"], base_url, model, api_key)["route"]
        ok = got == case["expected"]
        correct += ok
        costly += (not ok and case["expected"] == "pipeline")  # complex task answered as 'direct'
        print(f"{'✓' if ok else '✗'} expected={case['expected']:<8} got={got:<8} {short_title(case['prompt'], 70)}")
    print(f"\naccuracy {correct}/{len(cases)} = {correct / len(cases):.0%}; "
          f"costly misroutes (pipeline->direct): {costly}")
    return 0 if costly == 0 else 1


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="Sith Flow: triage -> expand -> execute -> verify -> summarize")
    ap.add_argument("prompt", nargs="?", help="user request (or use --prompt-file)")
    ap.add_argument("--prompt-file", type=Path)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--pipeline", action="store_true", help="skip triage, always run the full pipeline")
    mode.add_argument("--direct", action="store_true", help="skip triage, plain one-shot hermes answer")
    mode.add_argument("--triage-only", action="store_true", help="print the routing decision and exit")
    mode.add_argument("--cancel", type=Path, metavar="RUN_DIR", help="stop a running pipeline run")
    mode.add_argument("--eval-triage", type=Path, metavar="CASES_JSON", help="score the router on a test set")
    mode.add_argument("--status", nargs="?", const="latest", metavar="RUN_DIR", help="show a run (default: latest)")
    mode.add_argument("--watch", nargs="?", const="latest", metavar="RUN_DIR",
                      help="follow a run live in this terminal (default: latest); Ctrl+C stops watching only")
    mode.add_argument("--models", action="store_true", help="show which model each role uses")
    mode.add_argument("--discover", action="store_true", help="list the model servers on this LAN (for http://auto presets)")
    mode.add_argument("--selftest", action="store_true",
                      help="deterministic tests of the evidence gate, sandbox, loop limits and claude_run (no LLM)")
    mode.add_argument("--follow", type=Path, metavar="RUN_DIR",
                      help="re-attach the supervisor (evidence gate) to a run, e.g. after an unblock; blocks like --wait")
    mode.add_argument("--amend-check", nargs=3, metavar=("RUN_DIR", "AC_ID", "COMMAND"),
                      help="the user replaces a locked check (COMMAND '-' = judge it by hand); logged in the lock")
    mode.add_argument("--release", type=Path, metavar="RUN_DIR",
                      help="accept a run whose evidence gate failed: let the summarizer write the report")
    mode.add_argument("--check-local", action="store_true",
                      help=f"check the local LLM used by pipeline roles (exit {EXIT_LOCAL_DOWN} if down)")
    mode.add_argument("--mode", metavar="local|api[:P]|hybrid[:P]", help="switch all roles local/API in one step")
    mode.add_argument("--set", action="append", metavar="ROLE=PRESET", help="switch one role (repeatable)")
    mode.add_argument("--set-key", metavar="PRESET", help="save an API key for a preset (interactive)")
    mode.add_argument("--sync", action="store_true", help="re-apply models.env (incl. roles following Sith)")
    mode.add_argument("--bench", nargs="*", metavar="PRESET", help="measure TTFT and tokens/s per preset (default: all usable)")
    ap.add_argument("--bench-runs", type=int, default=2, help="runs per preset with --bench")
    ap.add_argument("--key-stdin", action="store_true", help="with --set-key: read the key from stdin (only while Sith is local)")
    ap.add_argument("--no-jedi", action="store_true", help="with --mode: leave Sith's model unchanged")
    ap.add_argument("--wait", action="store_true", help="block until the report is ready or a stage needs input")
    ap.add_argument("--api-fallback", action="store_true",
                    help="with --wait: if the local LLM is down, run this task on API, then switch back")
    ap.add_argument("--poll", type=int, default=15, help="seconds between status checks with --wait")
    ap.add_argument("--wait-timeout", type=int, default=4 * 3600)
    ap.add_argument("--model-for", action="append", default=[], metavar="STAGE=PRESET",
                    help="this run only: put a stage (expand|execute|summarize) on an API preset from models.env")
    ap.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    args = ap.parse_args()

    if args.models:
        return flow_models.show()
    if args.selftest:
        return subprocess.run([sys.executable, str(ROOT / "evals" / "test_harness.py")]).returncode
    if args.release:
        return release_run(args.release)
    if args.amend_check:
        run_dir, ac_id, cmd = Path(args.amend_check[0]), args.amend_check[1].upper(), args.amend_check[2]
        try:
            item = flow_gate.amend_check(run_dir, ac_id, None if cmd == "-" else cmd)
        except (KeyError, ValueError, OSError) as exc:
            print(f"✗ {exc}")
            return 1
        print(f"✓ {ac_id} → {item['check'] or '(judged by hand)'}  (logged as amended by the user)\n"
              f"  re-check now: python3 {ROOT / 'scripts' / 'flow_gate.py'} check {run_dir}")
        return 0
    if args.follow:
        run = json.loads((args.follow / "run.json").read_text(encoding="utf-8"))
        print(f"Sith Flow · {task_title((args.follow / 'REQUEST.md').read_text(encoding='utf-8'))}")
        print(f"  run     {args.follow}", flush=True)
        return wait_for(run, args.poll, args.wait_timeout)
    if args.mode or args.set:
        FALLBACK_MARK.unlink(missing_ok=True)  # an explicit choice wins over a pending switch-back
    if args.mode:
        cfg = flow_models.read_env_file(flow_models.MODELS_ENV)
        return flow_models.apply(flow_models.plan_mode(args.mode, cfg, include_jedi=not args.no_jedi))
    if args.set:
        return flow_models.apply(flow_models.plan_set(args.set))
    if args.set_key:
        return flow_models.set_key(args.set_key, from_stdin=args.key_stdin)
    if args.discover:
        return flow_models.discover()
    if args.sync:
        cfg = flow_models.read_env_file(flow_models.MODELS_ENV)
        # Sith is left alone: its model may have been chosen with `hermes model`.
        code = flow_models.apply({r: cfg.get(f"ROLE_{r}", "LOCAL") for r in flow_models.ROLES if r != "JEDI"})
        flow_models.sync_jedi_fallback(cfg)
        return code
    if args.bench is not None:
        import flow_bench
        return flow_bench.run(args.bench, runs=args.bench_runs)
    if args.status:
        return show_status(None if args.status == "latest" else Path(args.status), args.runs_dir)
    if args.watch:
        run_dir = latest_run(args.runs_dir) if args.watch == "latest" else Path(args.watch)
        if not run_dir or not (run_dir / "run.json").exists():
            print("no runs yet")
            return 1
        if not sys.stdout.isatty():  # asked from chat: a log can't redraw, so open a live window + give a snapshot
            opened = open_watch_window(run_dir.resolve())
            print("live view opened in a new Terminal window\n" if opened
                  else f"(no window could be opened - in a terminal run: hflow --watch {run_dir})\n")
            return show_status(run_dir, args.runs_dir)
        print(f"Sith Flow · {task_title((run_dir / 'REQUEST.md').read_text(encoding='utf-8'))}")
        print(f"  run     {run_dir}", flush=True)
        try:
            return wait_for(json.loads((run_dir / "run.json").read_text(encoding="utf-8")),
                            args.poll, args.wait_timeout)
        except KeyboardInterrupt:
            print("\nStopped watching - the run keeps going.")
            return 130

    fallback_release()  # restore if a fallback run was killed before it could switch back
    api_key = os.environ.get(DEFAULT_KEY_ENV) or os.environ.get("HFLOW_LLM_KEY")
    overrides = parse_model_overrides(args.model_for)
    if args.api_fallback and not args.wait:
        ap.error("--api-fallback needs --wait (the switch back happens when the run ends)")

    if args.check_local:
        if DRY_RUN:
            print("✓ local LLM: (dry run) not checked")
            return 0
        return check_local(overrides)
    if args.cancel:
        return cancel_run(args.cancel)
    if args.eval_triage:
        return eval_triage(args.eval_triage, args.base_url, args.model, api_key)

    if args.prompt_file and str(args.prompt_file) == "-":  # heredoc: write the brief and dispatch in one call
        prompt = sys.stdin.read()
    else:
        prompt = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else args.prompt
    if not prompt or not prompt.strip():
        ap.error("a prompt is required")
    prompt = prompt.strip()

    if args.pipeline:
        route = {"route": "pipeline", "reason": "forced by --pipeline"}
    elif args.direct:
        route = {"route": "direct", "reason": "forced by --direct"}
    else:
        route = triage(prompt, args.base_url, args.model, api_key)
    if not (args.pipeline or args.direct) or args.triage_only:
        print(f"→ route: {route['route']}  ({route['reason']})", flush=True)

    if args.triage_only:
        return 0
    if route["route"] == "direct":
        os.execvp("hermes", ["hermes", "chat", "-q", prompt, "--oneshot"])

    print(f"Sith Flow · {task_title(prompt)}", flush=True)
    if DRY_RUN:  # evals of Sith's routing: record the dispatch, start nothing
        log = Path(os.environ.get("HFLOW_DRY_RUN_LOG", DEFAULT_RUNS_DIR / ".dry-run.jsonl"))
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.time(), "argv": sys.argv[1:], "prompt": prompt}, ensure_ascii=False) + "\n")
        print(f"  (dry run) pipeline not started · models {models_summary(overrides)}")
        return 0
    if missing := missing_inputs(prompt):
        for path in missing:
            print(f"✗ input not found: {path}")
        print("  The request reads a file that does not exist. Ask the user for the right path "
              "(or to create the file); nothing was started.")
        return EXIT_MISSING_INPUT
    on_fallback = args.wait and fallback_join()
    if not on_fallback and (code := check_local(overrides, report=not args.api_fallback)) != 0:
        if not args.api_fallback or fallback_start() != 0:
            return code
        on_fallback = True
    elif not on_fallback:
        print(f"  models  {models_summary(overrides)}")
    else:
        print("  models  API · joined the API fallback of a run that is still going")
    try:
        run = start_pipeline(prompt, args.runs_dir, overrides)
        print(f"  run     {run['run_dir']}", flush=True)
        if not args.wait:
            print("\nWatch live: hflow --watch   |   snapshot: hflow --status   |   report: <run dir>/REPORT.md")
            return 0
        try:
            return wait_for(run, args.poll, args.wait_timeout)
        except KeyboardInterrupt:
            print(f"\nStopped watching - the run keeps going. Cancel it with:\n"
                  f"  hflow --cancel {run['run_dir']}")
            return 130
    finally:
        if on_fallback:
            fallback_release(os.getpid())


if __name__ == "__main__":
    sys.exit(main())
