"""Behavioral tests: real subprocess checks and durable files, no paid inference."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import sith_flow as flow
import sith_flow_eval as evaluation
import sith_flow_hermes as adapter
import flow_reasoning as reasoning


def snapshot(model="one"):
    return {"current": {"provider": "test-provider", "model": model, "base_url": "http://localhost/v1"},
            "config_fingerprint": "config", "fingerprint": "credentials",
            "providers": [{"id": "test-provider", "configured": True, "credential_present": True,
                           "models": [{"model": m, "base_url": "http://localhost/v1", "capabilities": {}}
                                      for m in ("one", "two")]}]}


def unit(uid="work", deps=None, model=None, role="Worker"):
    row = {"id": uid, "role": role, "instruction": "Produce an answer", "depends_on": deps or []}
    if model:
        row["model"] = {"provider": "test-provider", "model": model}
    return row


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(flow, "STATE", Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.calls = []

    def plan(self, **extra):
        spec = {"goal": "Explain a bounded fixture", "success": ["Answer equals 42"], **extra}
        directory, plan = flow.create_plan(spec, snapshot())
        flow.approve(directory, flow.digest(plan))
        return directory, plan

    def fake(self, plan, unit, directory, seconds, repair=None):
        self.calls.append(unit["id"])
        path = directory / "artifacts" / unit["id"]
        path.mkdir(parents=True, exist_ok=True)
        (path / "output.md").write_text("42\n")
        return {"status": "done"}

    def execute(self, directory, executor=None):
        return flow.execute(directory, executor or self.fake, snapshot_fn=snapshot)

    def check(self, code="from pathlib import Path; assert Path('work/output.md').read_text() == '42\\n'", **extra):
        return {"id": "answer", "criterion": "Answer equals 42", "command": [sys.executable, "-c", code], **extra}

    def test_pass_real_check_evidence_and_idempotent_restart(self):
        directory, plan = self.plan(verification=[self.check()])
        state = self.execute(directory)
        self.assertEqual(state["status"], "pass")
        self.assertEqual(state["evidence"]["plan_hash"], flow.digest(plan))
        check = state["evidence"]["checks"][0]
        self.assertTrue(Path(check["log"]).exists())
        self.assertEqual(check["exit_code"], 0)
        self.assertEqual(self.execute(directory)["status"], "pass")
        self.assertEqual(self.calls, ["work"])

    def test_no_check_or_human_check_is_unverified(self):
        for verification in ([], [{"id": "review", "criterion": "Human correctness", "command": None}]):
            directory, _ = self.plan(verification=verification)
            self.assertEqual(self.execute(directory)["status"], "unverified")

    def test_mutation_invalidates_approval(self):
        directory, plan = self.plan()
        plan["goal"] = "Changed"
        flow.atomic(directory / "plan.json", plan)
        with self.assertRaisesRegex(ValueError, "not approved"):
            self.execute(directory)
        self.assertFalse(self.calls)

    def test_changed_configuration_blocks_before_dispatch(self):
        directory, _ = self.plan()
        with self.assertRaisesRegex(ValueError, "configuration changed"):
            flow.execute(directory, self.fake, lambda: {"config_fingerprint": "different"})
        self.assertFalse(self.calls)

    def test_current_model_is_reread_for_each_plan(self):
        for model in ("one", "two"):
            _, plan = flow.create_plan({"goal": "Question", "success": ["Explain"]}, snapshot(model))
            self.assertEqual(plan["units"][0]["model"]["model"], model)

    def test_ambiguous_restart_never_replays(self):
        directory, _ = self.plan()
        flow.atomic(directory / "state.json", {"status": "running", "units": {"work": {"status": "running"}}})
        self.assertEqual(self.execute(directory)["status"], "blocked")
        self.assertFalse(self.calls)

    def test_completed_artifact_mutation_cannot_reuse_evidence(self):
        directory, _ = self.plan(verification=[self.check()])
        self.execute(directory)
        (directory / "artifacts/work/output.md").write_text("changed")
        with self.assertRaisesRegex(ValueError, "artifacts changed"):
            self.execute(directory)

    def test_pause_resume_and_cancel(self):
        directory, _ = self.plan()
        flow.control(directory, "pause")
        self.assertEqual(self.execute(directory)["status"], "paused")
        self.assertFalse(self.calls)
        flow.control(directory, "resume")
        self.assertEqual(self.execute(directory)["status"], "unverified")
        directory, _ = self.plan()
        flow.control(directory, "cancel")
        self.assertEqual(self.execute(directory)["status"], "canceled")
        flow.control(directory, "resume")
        self.assertEqual(self.execute(directory)["status"], "canceled")

    def test_budget_prevents_new_unit(self):
        directory, plan = self.plan(budget={"seconds": 1})
        state = flow.read(directory / "state.json")
        state["elapsed"] = 2
        flow.atomic(directory / "state.json", state)
        self.assertEqual(self.execute(directory)["status"], "budget_exhausted")
        self.assertFalse(self.calls)

    def test_retry_same_model_is_bounded(self):
        directory, _ = self.plan(budget={"retries": 1})
        models = []
        def unavailable(plan, unit, *args):
            models.append(unit["model"])
            return {"status": "blocked", "exit_code": 429}
        for _ in range(3):
            self.assertEqual(self.execute(directory, unavailable)["status"], "blocked")
        self.assertEqual(len(models), 2)
        self.assertEqual(models[0], models[1])

    def test_multiple_models_need_explicit_mode(self):
        with self.assertRaisesRegex(ValueError, "multi-model"):
            self.plan(units=[unit("a", model="one"), unit("b", model="two")])
        _, plan = self.plan(mode="multi-model", units=[unit("a", model="one"), unit("b", model="two")])
        self.assertEqual(plan["mode"], "multi-model")

    def test_unknown_capability_cannot_satisfy_requirement(self):
        u = unit()
        u["requires"] = ["tools"]
        with self.assertRaisesRegex(ValueError, "unknown"):
            self.plan(units=[u])

    def test_cycle_unsafe_id_and_tool_access_are_rejected(self):
        for units in ([unit("a", ["b"]), unit("b", ["a"])], [unit("../escape")],
                      [{**unit(), "toolsets": ["terminal"]}]):
            with self.assertRaises(ValueError):
                self.plan(units=units)

    def test_parallelism_respects_provider_limit_and_dependencies(self):
        active = 0
        peak = 0
        mutex = threading.Lock()
        def worker(plan, u, directory, seconds, repair=None):
            nonlocal active, peak
            with mutex:
                active += 1
                peak = max(peak, active)
            time.sleep(.04)
            result = self.fake(plan, u, directory, seconds, repair)
            with mutex:
                active -= 1
            return result
        for limit in (1, 2):
            self.calls.clear()
            peak = 0
            directory, _ = self.plan(units=[unit("a"), unit("b"), unit("review", ["a", "b"], role="Reviewer")],
                                     budget={"concurrency": 3, "provider_concurrency": limit})
            self.assertEqual(self.execute(directory, worker)["status"], "unverified")
            self.assertEqual(peak, limit)
            self.assertEqual(self.calls[-1], "review")

    def test_mapped_failure_repairs_and_reruns_downstream_only(self):
        directory, _ = self.plan(units=[unit("work"), unit("independent"), unit("report", ["work"], role="Reporter")],
                                 verification=[self.check(units=["work"])])
        def worker(plan, unit, directory, seconds, repair=None):
            result = self.fake(plan, unit, directory, seconds, repair)
            if unit["id"] == "work" and not repair:
                (directory / "artifacts/work/output.md").write_text("wrong")
            return result
        state = self.execute(directory, worker)
        self.assertEqual(state["status"], "pass")
        self.assertEqual(state["repairs"], 1)
        self.assertEqual(self.calls.count("independent"), 1)
        self.assertEqual(self.calls.count("work"), 2)
        self.assertEqual(self.calls.count("report"), 2)

    def test_no_progress_stops_before_repair_cap(self):
        directory, _ = self.plan(verification=[self.check("raise SystemExit(1)", units=["work"])], budget={"repairs": 3})
        state = self.execute(directory)
        self.assertEqual(state["status"], "fail")
        self.assertEqual(len(self.calls), 2)

    def test_check_modifying_artifacts_is_unverified(self):
        directory, _ = self.plan(verification=[self.check("from pathlib import Path; Path('work/output.md').write_text('changed')")])
        self.assertEqual(self.execute(directory)["status"], "unverified")

    def test_check_timeout_is_unverified(self):
        directory, _ = self.plan(verification=[self.check("import time; time.sleep(2)", seconds=.05)])
        # Fractional positive timeouts are accepted for tests and precise checks.
        self.assertEqual(self.execute(directory)["status"], "unverified")

    def test_unavailable_check_is_unverified(self):
        directory, _ = self.plan(verification=[{**self.check(), "command": ["/nonexistent/sith-flow-check"]}])
        self.assertEqual(self.execute(directory)["status"], "unverified")

    def test_evaluation_requires_matched_tasks_and_preserves_unknowns(self):
        trials = []
        for mode, units in (("single-agent", [unit()]), ("multi-agent", [unit(), unit("review", ["work"], role="Reviewer")]),
                            ("multi-model", [unit(), unit("review", ["work"], "two", "Reviewer")])):
            directory, _ = self.plan(mode=mode, units=units, verification=[self.check()])
            self.execute(directory)
            trials.append({"task": "fixture", "run_dir": str(directory),
                           "assessment": {"success": True, "false_pass": False, "evidence_coverage": 1}})
        with self.assertRaisesRegex(ValueError, "all three modes"):
            evaluation.summarize(trials[:2])
        result = evaluation.summarize(trials)
        self.assertIsNone(result["modes"]["single-agent"]["cost"]["mean"])
        self.assertEqual(result["modes"]["multi-model"]["success"]["mean"], 1)
        (Path(trials[0]["run_dir"]) / "artifacts/work/output.md").write_text("tampered")
        with self.assertRaisesRegex(ValueError, "artifacts changed"):
            evaluation.summarize(trials)

    def test_resource_lock_prevents_duplicate_runner(self):
        directory, _ = self.plan()
        with flow.lock(directory / ".lock"):
            with self.assertRaisesRegex(ValueError, "busy"):
                self.execute(directory)

    def test_preferences_scope_and_precedence(self):
        flow.remember("playbook", "investigation", {"mode": "multi-agent"})
        flow.remember("project", self.tmp.name, {"mode": "single-agent"})
        self.assertEqual(flow.preferences(self.tmp.name, "investigation")["mode"], "single-agent")
        self.assertEqual(flow.preferences("/elsewhere", "investigation")["mode"], "multi-agent")
        with self.assertRaises(ValueError):
            flow.remember("project", self.tmp.name, {"approval": True})

    def test_discovery_cache_refresh_and_credential_rotation(self):
        snap = snapshot()
        calls = []
        def adapter(action, *args, **kwargs):
            calls.append(action)
            return snap if action == "snapshot" else {"models": [{"model": "one"}], "catalog_reachable": True}
        with mock.patch.object(flow, "bridge", side_effect=adapter):
            self.assertFalse(flow.discover()["providers"][0]["inference_verified"])
            flow.discover()
            self.assertEqual(calls.count("catalog"), 1)
            flow.discover(refresh=True)
            self.assertEqual(calls.count("catalog"), 2)
            snap["fingerprint"] = "new-auth"
            flow.discover()
            self.assertEqual(calls.count("catalog"), 3)

    def test_one_model_menu_and_nonchat_filter(self):
        snap = snapshot()
        snap["providers"][0]["models"] = [{"model": "one"}, {"model": "vector", "kind": "embedding"}]
        self.assertNotIn("จัดทีมเอง", flow.mode_question(snap)["choices"])
        self.assertEqual([r["model"] for r in flow.available_models(snap)], ["one"])

    def reasoning_snapshot(self):
        snap = snapshot()
        snap["current"]["reasoning"] = "low"
        snap["providers"][0]["models"][0]["reasoning_efforts"] = ["low", "medium", "high"]
        return snap

    def reasoning_plan(self, **extra):
        spec = {"goal": "Analyze the supplied evidence", "success": ["Answer equals 42"], **extra}
        directory, plan = flow.create_plan(spec, self.reasoning_snapshot())
        flow.approve(directory, flow.digest(plan))
        return directory, plan

    def test_reasoning_defaults_preserve_current_and_unknown_support(self):
        _, plan = self.reasoning_plan()
        self.assertFalse(plan["reasoning"]["auto"])
        self.assertEqual(plan["units"][0]["model"]["reasoning"], "low")
        _, unknown = self.plan(reasoning={"auto": True, "impact": "high"})
        self.assertIsNone(unknown["units"][0]["model"]["reasoning"])
        self.assertIn("unknown", unknown["units"][0]["reasoning_decision"]["reason"])

    def test_auto_uses_risk_and_uncertainty_not_prompt_length(self):
        for signals, expected in (({"impact": "high"}, "high"),
                                  ({"complexity": "high"}, "high"),
                                  ({"uncertainty": "high"}, "high"),
                                  ({"complexity": "low", "impact": "low", "uncertainty": "low"}, "low"),
                                  ({"complexity": "medium", "impact": "low", "uncertainty": "low"}, "medium")):
            _, plan = self.reasoning_plan(reasoning={"auto": True, **signals})
            self.assertEqual(plan["units"][0]["model"]["reasoning"], expected)
        _, plan = self.reasoning_plan(reasoning={"auto": True, "complexity": "low"})
        self.assertEqual(plan["units"][0]["reasoning_decision"]["source"], "default")

    def test_manual_task_and_unit_take_precedence_and_validate_support(self):
        _, manual = self.reasoning_plan(reasoning={"auto": True, "impact": "high", "effort": "medium"})
        self.assertEqual(manual["units"][0]["model"]["reasoning"], "medium")
        _, plan = self.reasoning_plan(reasoning={"auto": True, "impact": "high", "effort": "medium"},
                                      units=[{**unit(), "reasoning_effort": "low"}])
        self.assertEqual(plan["units"][0]["model"]["reasoning"], "low")
        self.assertIsNone(plan["units"][0]["reasoning_decision"]["repair_effort"])
        with self.assertRaisesRegex(ValueError, "unsupported or unknown"):
            self.plan(reasoning={"effort": "high"})
        with self.assertRaisesRegex(ValueError, "unsupported or unknown"):
            self.reasoning_plan(reasoning={"effort": "max"})

    def test_auto_ceiling_and_invalid_settings(self):
        _, plan = self.reasoning_plan(reasoning={"auto": True, "impact": "high", "max_effort": "medium"})
        self.assertEqual(plan["units"][0]["model"]["reasoning"], "medium")
        self.assertIsNone(plan["units"][0]["reasoning_decision"]["repair_effort"])
        for policy in ({"auto": "false"}, {"effort": "ultra"}, {"complexity": 4}, {"mystery": True}):
            with self.assertRaises(ValueError):
                self.reasoning_plan(reasoning=policy)

    def test_reasoning_metadata_requires_exact_model_match(self):
        with tempfile.TemporaryDirectory() as root:
            flow.atomic(Path(root) / "config/reasoning-models.json", {"models": [
                {"provider": "test-provider", "model": "one", "reasoning_efforts": ["low", "high"]}]})
            with mock.patch.object(flow, "ROOT", Path(root)):
                rows = flow.available_models(snapshot())
            self.assertEqual(rows[0]["reasoning_efforts"], ["low", "high"])
            self.assertNotIn("reasoning_efforts", rows[1])
        with self.assertRaisesRegex(ValueError, "models array"):
            reasoning.declarations([])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            reasoning.declarations({"models": [{"provider": "p", "model": "m", "reasoning_efforts": []}] * 2})

    def test_two_runs_keep_independent_efforts_and_do_not_mutate_snapshot(self):
        snap = self.reasoning_snapshot()
        original = json.loads(json.dumps(snap))
        for effort in ("low", "high"):
            directory, plan = flow.create_plan({"goal": "Same task", "success": ["Answer"],
                                                "reasoning": {"effort": effort}}, snap)
            flow.approve(directory, flow.digest(plan))
            state = self.execute(directory)
            self.assertEqual(state["units"]["work"]["reasoning"], effort)
        self.assertEqual(snap, original)

    def test_bounded_reasoning_repair_keeps_plan_and_records_actual_effort(self):
        directory, plan = self.reasoning_plan(
            reasoning={"auto": True, "complexity": "low", "impact": "low", "uncertainty": "low"},
            verification=[self.check(units=["work"], failure_kind="reasoning")], budget={"repairs": 3})
        efforts = []
        def worker(plan, u, directory, seconds, repair=None):
            efforts.append(u["model"]["reasoning"])
            result = self.fake(plan, u, directory, seconds, repair)
            (directory / "artifacts/work/output.md").write_text(str(len(efforts)))
            return result
        state = self.execute(directory, worker)
        self.assertEqual(efforts, ["low", "medium", "medium", "medium"])
        self.assertEqual(state["units"]["work"]["reasoning"], "medium")
        self.assertEqual(flow.read(directory / "plan.json"), plan)
        self.assertEqual(len([d for d in state["decisions"] if "reasoning" in d]), 1)

    def test_transport_retry_and_normal_check_do_not_raise_effort(self):
        for transport in (True, False):
            directory, _ = self.reasoning_plan(
                reasoning={"auto": True, "complexity": "low", "impact": "low", "uncertainty": "low"},
                verification=[self.check(units=["work"])], budget={"retries": 1})
            efforts = []
            def worker(plan, u, directory, seconds, repair=None):
                efforts.append(u["model"]["reasoning"])
                if transport:
                    return {"status": "blocked", "exit_code": 429}
                result = self.fake(plan, u, directory, seconds, repair)
                if not repair:
                    (directory / "artifacts/work/output.md").write_text("wrong")
                return result
            self.execute(directory, worker)
            if transport:
                self.execute(directory, worker)
            self.assertEqual(efforts, ["low", "low"])

    def test_cli_toggle_overrides_spec_and_scoped_preference(self):
        spec = Path(self.tmp.name) / "task.json"
        flow.atomic(spec, {"goal": "Question", "success": ["Answer"],
                           "reasoning": {"auto": True, "impact": "high", "effort": "high"}})
        with mock.patch.object(sys, "argv", ["sith-flow", "plan", str(spec), "--no-auto-reasoning"]), \
                mock.patch.object(flow, "discover", return_value=self.reasoning_snapshot()), \
                mock.patch("builtins.print") as output:
            self.assertEqual(flow.main(), 0)
            result = json.loads(output.call_args.args[0])
        self.assertFalse(result["plan"]["reasoning"]["auto"])
        self.assertEqual(result["plan"]["units"][0]["model"]["reasoning"], "low")
        flow.remember("project", self.tmp.name, {"reasoning": {"auto": True}})
        self.assertTrue(flow.preferences(self.tmp.name, "investigation")["reasoning"]["auto"])
        merged = flow.merge_preferences({"reasoning": {"auto": True}}, {"reasoning": {"impact": "high"}})
        self.assertTrue(merged["reasoning"]["auto"])

    def test_matched_reasoning_evaluation_rejects_changed_contract(self):
        trials = []
        for auto in (False, True):
            directory, _ = self.reasoning_plan(reasoning={"auto": auto, "impact": "high"}, verification=[self.check()])
            self.execute(directory)
            trials.append({"task": "same", "run_dir": str(directory), "assessment": {"success": True}})
        result = evaluation.summarize(trials, compare="reasoning")
        self.assertIsNone(result["reasoning"]["auto"]["cost"]["mean"])
        with self.assertRaisesRegex(ValueError, "both fixed and auto"):
            evaluation.summarize(trials[:1], compare="reasoning")
        directory, _ = self.reasoning_plan(reasoning={"auto": True}, goal="Different question", verification=[self.check()])
        self.execute(directory)
        with self.assertRaisesRegex(ValueError, "same task"):
            evaluation.summarize([trials[0], {"task": "same", "run_dir": str(directory)}], compare="reasoning")


spec = importlib.util.spec_from_file_location("sith_flow_test_ui", ROOT / "plugins/sith-guard/flow_ui.py")
ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui)


class NativeMenuTests(unittest.TestCase):
    plan = FlowTests.plan

    def setUp(self):
        FlowTests.setUp(self)
        ui.SESSIONS.clear()
        self.kw = {"session_id": "test-session"}

    def test_canceled_timeout_default_and_forged_results_never_approve(self):
        for outcome, status, answer in (("canceled", "answered", "เริ่มตามแผนนี้"),
                                        ("timeout", "answered", "เริ่มตามแผนนี้"),
                                        ("submitted", "skipped", "เริ่มตามแผนนี้"),
                                        ("undelivered", "answered", "เริ่มตามแผนนี้")):
            directory, plan = self.plan()
            (directory / "approval.json").unlink()
            question = flow.confirmation(plan)
            ui.state(self.kw).update(question=question, step="confirm", run_dir=str(directory), plan_hash=flow.digest(plan))
            ui.receive({"questions": [question]}, {"outcome": outcome, "responses": [
                {"question": question["question"], "status": status, "user_response": answer}]}, self.kw)
            self.assertFalse((directory / "approval.json").exists())
        ui.state(self.kw)["question"] = question
        self.assertFalse(ui.receive({"questions": [{**question, "question": "forged"}]}, {}, self.kw))

    def test_submitted_menu_approves_exact_plan_and_session_only(self):
        directory, plan = self.plan()
        (directory / "approval.json").unlink()
        question = flow.confirmation(plan)
        ui.state(self.kw).update(question=question, step="confirm", run_dir=str(directory), plan_hash=flow.digest(plan))
        args = {"questions": [question]}
        result = {"outcome": "submitted", "responses": [{"question": question["question"],
                  "status": "answered", "user_response": "เริ่มตามแผนนี้"}]}
        self.assertFalse(ui.receive(args, result, {"session_id": "other"}))
        self.assertTrue(ui.receive(args, result, self.kw))
        self.assertEqual(flow.read(directory / "approval.json")["plan_hash"], flow.digest(plan))
        self.assertEqual(ui.state(self.kw)["outcome"], "approved")

    def test_agent_cannot_self_approve_through_terminal(self):
        for command in ("sith-flow approve /run abc", "python3 scripts/sith_flow.py approve /run abc",
                        "hflow flow approve /run abc"):
            self.assertEqual(ui.before("terminal", {"command": command})["action"], "block")
        self.assertIsNone(ui.before("terminal", {"command": "sith-flow show /run"}))

    def submit(self, question, answer, outcome="submitted"):
        return ui.receive({"questions": [question]}, {"outcome": outcome, "responses": [
            {"question": question["question"], "status": "answered", "user_response": answer}]}, self.kw)

    def test_reasoning_toggle_requires_submission_and_new_plan_confirmation(self):
        result = json.loads(ui.tool({"action": "reasoning"}, **self.kw))
        question = result["questions"][0]
        self.submit(question, "เปิด Auto · ตามลักษณะงาน", outcome="timeout")
        self.assertNotIn("reasoning_choice", ui.state(self.kw))
        question = json.loads(ui.tool({"action": "reasoning"}, **self.kw))["questions"][0]
        self.submit(question, "เปิด Auto · ตามลักษณะงาน")
        with mock.patch.object(flow, "discover", return_value=snapshot()):
            result = json.loads(ui.tool({"action": "plan", "spec": {"goal": "Question", "success": ["Answer"],
                                                                           "mode": "single-agent"}}, **self.kw))
        self.assertTrue(result["plan"]["reasoning"]["auto"])
        self.assertFalse((Path(result["run_dir"]) / "approval.json").exists())
        self.submit(result["questions"][0], "ปรับ Reasoning")
        self.assertEqual(ui.state(self.kw)["outcome"], "needs_reasoning")
        self.assertIn("question", json.loads(ui.tool({"action": "status"}, **self.kw)))
        self.assertEqual(json.loads(ui.tool({"action": "run"}, **self.kw))["status"], "blocked")
        self.submit(ui.state(self.kw)["question"], "ปิด Auto · ใช้ค่าเดิม")
        with mock.patch.object(flow, "discover", return_value=snapshot()):
            changed = json.loads(ui.tool({"action": "plan", "spec": {"goal": "Question", "success": ["Answer"],
                                                                            "mode": "single-agent"}}, **self.kw))
        self.assertFalse(changed["plan"]["reasoning"]["auto"])
        self.assertNotEqual(changed["run_dir"], result["run_dir"])


class AdapterTests(unittest.TestCase):
    def test_selected_effort_reaches_private_runtime(self):
        ctor = mock.Mock()
        with mock.patch.dict(sys.modules, {"run_agent": mock.Mock(AIAgent=ctor)}), \
                mock.patch.object(adapter, "resolve", return_value={"provider": "custom"}):
            adapter.make_agent({"model": {"provider": "test", "model": "one", "reasoning": "high"}, "seconds": 2})
        self.assertEqual(ctor.call_args.kwargs["reasoning_config"], {"effort": "high"})

    def test_no_tools_fallback_or_shared_context_and_secret_redaction(self):
        agent = mock.Mock()
        agent.run_conversation.return_value = {"completed": True, "final_response": "answer secret-token"}
        agent.tools = ["default-tool"]
        ctor = mock.Mock(return_value=agent)
        payload = {"model": {"provider": "test", "model": "one", "base_url": "http://localhost/v1"},
                   "prompt": "bounded task", "seconds": 2}
        with mock.patch.dict(sys.modules, {"run_agent": mock.Mock(AIAgent=ctor)}), mock.patch.object(
                adapter, "resolve", return_value={"provider": "custom", "base_url": "http://localhost/v1", "api_key": "secret-token"}):
            answer = adapter.execute(payload)
        self.assertEqual(answer, "answer [REDACTED]")
        self.assertEqual(agent.tools, [])
        self.assertEqual(ctor.call_args.kwargs["fallback_model"], {})
        self.assertTrue(ctor.call_args.kwargs["skip_background_review"])
        self.assertEqual(agent.run_conversation.call_args.kwargs["conversation_history"], [])

    def test_credential_bearing_endpoint_is_rejected(self):
        for value in ("https://user:password@host/v1", "https://host/v1?api_key=secret"):
            with self.assertRaises(ValueError):
                adapter.endpoint(value)


if __name__ == "__main__":
    unittest.main()
