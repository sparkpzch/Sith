"""Sith Flow native clarify menus. Only actual submitted UI results create approval."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("SITH_ROOT", Path(__file__).resolve().parents[2]))
if not (ROOT / "scripts" / "sith_flow.py").exists():
    ROOT = Path.home() / "Downloads" / "_Work" / "Sith"
sys.path.insert(0, str(ROOT / "scripts"))
import sith_flow as flow  # noqa: E402

SESSIONS = {}


def sid(kw):
    return str(kw.get("session_id") or kw.get("session_key") or "default")


def state(kw):
    return SESSIONS.setdefault(sid(kw), {})


def pending(args, kw):
    question = state(kw).get("question")
    questions = args.get("questions") or ([args] if "question" in args else [])
    return bool(question and len(questions) == 1 and
                questions[0].get("question") == question["question"] and
                questions[0].get("choices") == question["choices"])


def before(tool_name, args):
    if tool_name == "terminal":
        command = str(args.get("command", ""))
        if re.search(r"(?:sith[-_]flow(?:\.py)?|hflow(?:\.py)?\s+flow)\s+approve\b", command):
            return {"action": "block", "message": "Sith Flow CLI approval is for the operator. Submit the native plan confirmation; the agent cannot approve itself."}
    if tool_name in ("write_file", "patch", "execute_code", "terminal"):
        text = json.dumps(args)
        if "approval.json" in text and ("sith-flow" in text or "sith_flow" in text):
            return {"action": "block", "message": "Sith Flow approvals are written only from submitted native confirmation results."}
    return None


def receive(args, result, kw):
    st = state(kw)
    if not pending(args or {}, kw):
        return False
    question = st.pop("question")
    try:
        data = json.loads(result) if isinstance(result, str) else result
    except (ValueError, TypeError):
        data = {}
    responses = data.get("responses") or []
    selected = [r.get("user_response") for r in responses if isinstance(r, dict) and
                r.get("question") == question["question"] and r.get("status") == "answered"]
    if data.get("outcome") != "submitted" or len(selected) != 1 or selected[0] not in question["choices"]:
        st["outcome"] = "paused"  # timeout, skip, cancellation, unavailable delivery
        return True
    answer = selected[0]
    if st["step"] == "mode":
        st["mode_choice"] = answer
        st["outcome"] = "canceled" if answer == "ยกเลิก" else "mode_selected"
    elif st["step"] == "confirm":
        st["outcome"] = {"เริ่มตามแผนนี้": "approved", "ยกเลิก": "canceled",
                         "เก็บเป็นแผนก่อน": "planned"}.get(answer, "adjust")
        if st["outcome"] == "approved":
            try:
                flow.approve(st["run_dir"], st["plan_hash"], source="clarify:" + sid(kw))
            except (ValueError, OSError):
                st["outcome"] = "plan_changed"
        elif answer == "ปรับ Reasoning":
            st.update(step="reasoning", question=flow.reasoning_question(), outcome="needs_reasoning")
    elif st["step"] == "reasoning":
        if answer == "ยกเลิก":
            st["outcome"] = "paused"
        else:
            st["reasoning_choice"] = ({"auto": True} if answer.startswith("เปิด Auto") else
                                      {"auto": False} if answer.startswith("ปิด Auto") else
                                      {"auto": False, "effort": answer.split(": ", 1)[1]})
            st["outcome"] = "reasoning_selected"
    elif st["step"] == "remember":
        if answer == "บันทึกตามที่แสดง":
            try:
                flow.remember(**st["remember"])
                st["outcome"] = "remembered"
            except (ValueError, OSError):
                st["outcome"] = "invalid_preference"
        else:
            st["outcome"] = "not_remembered"
    return True


def tool(args, **kw):
    st = state(kw)
    action = args.get("action", "discover")
    try:
        if action == "discover":
            snapshot = flow.discover(bool(args.get("refresh")))
            provider_filter = args.get("provider")
            page = max(0, int(args.get("page", 0)))
            size = 20
            rows = flow.available_models(snapshot)
            if provider_filter:
                rows = [r for r in rows if r["provider"] == provider_filter]
            result = {"current": snapshot["current"], "checked_at": snapshot["checked_at"],
                      "providers": [{k: v for k, v in p.items() if k != "models"} for p in snapshot["providers"]],
                      "models": rows[page * size:(page + 1) * size], "page": page,
                      "model_count": len(rows), "has_more": (page + 1) * size < len(rows)}
            return json.dumps(result, ensure_ascii=False)
        if action == "reasoning":
            st.update(step="reasoning", question=flow.reasoning_question(), outcome="needs_reasoning")
            return json.dumps({"status": "needs_reasoning", "questions": [st["question"]]}, ensure_ascii=False)
        if action == "plan":
            spec = dict(args.get("spec") or {})
            if not spec.get("goal"):
                raise ValueError("goal required")
            if st.get("goal") is not None and st["goal"] != spec["goal"]:
                st.clear()
            st["goal"] = spec["goal"]
            # Remember preferences as suggestions, never as an approval or provider grant.
            prefs = flow.preferences(spec.get("project", str(ROOT)), spec.get("playbook", "investigation"))
            spec = flow.merge_preferences(prefs, spec)
            if st.get("reasoning_choice"):
                policy = dict(spec.get("reasoning") or {})
                policy.pop("effort", None)
                spec["reasoning"] = {**policy, **st["reasoning_choice"]}
            if st.get("outcome") == "needs_reasoning":
                return json.dumps({"status": "needs_reasoning", "questions": [st["question"]]}, ensure_ascii=False)
            if st.get("outcome") in ("paused", "canceled"):
                return json.dumps({"status": st["outcome"], "next": "wait for the user to resume"})
            if not spec.get("mode") and not st.get("mode_choice"):
                st.update(step="mode", question=flow.mode_question(flow.discover()))
                return json.dumps({"status": "needs_mode", "questions": [st["question"]]}, ensure_ascii=False)
            choice = st.get("mode_choice")
            if choice in ("แยกโมเดลทำงานกับโมเดลตรวจ", "จัดทีมเอง") and not spec.get("units"):
                return json.dumps({"status": "needs_team", "next": "propose discovered models per role; ask conditional clarify questions as needed"})
            if not spec.get("mode"):
                spec["mode"] = "multi-model" if choice in ("แยกโมเดลทำงานกับโมเดลตรวจ", "จัดทีมเอง") else (
                    "multi-agent" if len(spec.get("units", [])) > 1 else "single-agent")
            run_dir, plan = flow.create_plan(spec)
            st.update(run_dir=str(run_dir), plan_hash=flow.digest(plan), step="confirm",
                      question=flow.confirmation(plan), outcome="needs_confirmation")
            return json.dumps({"status": "needs_confirmation", "plan": plan, "run_dir": str(run_dir),
                               "questions": [st["question"]]}, ensure_ascii=False)
        if action == "status":
            result = {k: st[k] for k in ("outcome", "run_dir", "plan_hash", "mode_choice", "reasoning_choice", "question") if k in st}
            if st.get("run_dir"):
                result["state"] = flow.read(Path(st["run_dir"]) / "state.json")
            return json.dumps(result, ensure_ascii=False)
        if action in ("pause", "cancel", "resume"):
            if not st.get("run_dir"):
                if action == "resume" and st.get("goal"):
                    st.update(outcome="needs_mode", step="mode", question=flow.mode_question(flow.discover()))
                    return json.dumps({"status": "needs_mode", "questions": [st["question"]]}, ensure_ascii=False)
                raise ValueError("no run in this session")
            flow.control(st["run_dir"], action)
            if action != "resume":
                return json.dumps({"status": "requested", "action": action})
            st["outcome"] = "approved" if (Path(st["run_dir"]) / "approval.json").exists() else "planned"
        if action in ("run", "resume"):
            if st.get("outcome") != "approved":
                raise ValueError("submit the native confirmation menu first")
            run_dir = Path(st["run_dir"])
            if flow.digest(flow.read(run_dir / "plan.json")) != st["plan_hash"]:
                raise ValueError("plan changed; approval invalid")
            # The runner owns its process lock, checkpoint and duplicate suppression.
            log = run_dir / "runner.log"
            with log.open("a") as out:
                os.chmod(log, 0o600)
                process = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "sith_flow.py"), "run", str(run_dir)],
                                           stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL,
                                           start_new_session=True)
            return json.dumps({"status": "dispatched", "pid": process.pid, "run_dir": str(run_dir)})
        if action == "remember":
            values = args.get("preferences") or {}
            st.update(step="remember", remember={"scope": args["scope"], "key": args["key"], "values": values})
            st["question"] = {"question": "จำค่านี้ไหม? " + json.dumps(st["remember"], ensure_ascii=False),
                              "choices": ["บันทึกตามที่แสดง", "ใช้เฉพาะงานนี้", "ยกเลิก"]}
            return json.dumps({"questions": [st["question"]]}, ensure_ascii=False)
        raise ValueError("unknown action")
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        return json.dumps({"status": "blocked", "reason": str(exc)}, ensure_ascii=False)


def register(ctx):
    ctx.register_tool(name="sith_flow", toolset="sith_flow", schema={
        "name": "sith_flow",
        "description": "Sith Flow: read-only discovery, artifact plans, native confirmation, reasoning toggle/manual selection, run/status/pause/resume/cancel, scoped preferences. No inference before confirmation. Software uses code_run.py; live audit uses Aunda.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["discover", "plan", "reasoning", "status", "run", "pause", "resume", "cancel", "remember"]},
            "refresh": {"type": "boolean"}, "spec": {"type": "object"},
            "provider": {"type": "string"}, "page": {"type": "integer", "minimum": 0},
            "scope": {"type": "string", "enum": ["project", "playbook"]},
            "key": {"type": "string"}, "preferences": {"type": "object"}}, "required": ["action"]}},
        handler=tool)
