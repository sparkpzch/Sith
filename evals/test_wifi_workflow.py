"""Offline regressions for remembered-password advice and human-confirmed Wi-Fi plans.

No radio, VM, hashcat, credentials or real password capture is used.
"""
import importlib.util
import json
import re
import subprocess
import tempfile
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ap = module("wifi_advisor", "plugins/aunda-parallels/__init__.py")


class Advice(unittest.TestCase):
    def test_real_capture_preflight_rejects_raw_missing_empty_and_html_before_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / 'capture.cap'
            bad = Path(tmp) / 'bad.22000'
            bad.write_text('<html>not a handshake</html>')
            for path in (raw, bad, Path(tmp) / 'missing.22000'):
                with mock.patch.object(ap, '_crack_backend_setup', return_value=('hashcat', '', 'words', 'rules')), mock.patch.object(ap, '_backend_hashrate') as benchmark:
                    result = json.loads(ap.wifi_crack(None, {'action': 'advise', 'capture': str(path), 'capture_is_local': True}))
                self.assertIn('error', result)
                self.assertNotIn('plan_id', result)
                benchmark.assert_not_called()

    def test_capture_is_fingerprinted_before_confirmation_and_changes_block_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'owned.22000'
            path.write_text('WPA*01*' + '0' * 32 + '*001122334455*667788990011*4c6162***\n')
            with mock.patch.object(ap, '_crack_backend_setup', return_value=('hashcat', '', 'words', 'rules')), mock.patch.object(ap, '_backend_hashrate', return_value=1000):
                plan = json.loads(ap.wifi_crack(None, {'action': 'advise', 'capture': str(path), 'capture_is_local': True, 'hints': {'length': 9, 'charset': ['lower', 'digit']}}))
            self.assertEqual(set(re.findall(r'\?.', plan['mask_charset'])), {'?d', '?l'})
            self.assertEqual(len(plan['start_args']['capture_sha256']), 64)
            path.write_text(path.read_text().replace('0' * 32, '1' * 32))
            with mock.patch.object(ap, '_crack_launch_script') as launch:
                result = json.loads(ap.wifi_crack(None, {'action': 'start', **plan['start_args']}))
            self.assertIn('changed after advice', result['error'])
            launch.assert_not_called()

    def advise(self, **args):
        with mock.patch.object(ap, "_crack_backend_setup", return_value=("hashcat", "", "words", "rules")), \
             mock.patch.object(ap, "_backend_hashrate", return_value=1000), \
             mock.patch.object(ap, "_verified_crack_input", return_value=("/tmp/owned.22000", "a" * 64)):
            return json.loads(ap.wifi_crack(None, {"action": "advise", "capture": "/tmp/owned.22000", **args}))

    def test_plan_carries_measured_speed_bounded_budget_and_exact_start_arguments(self):
        plan = self.advise(hints={"length": 8, "charset": ["digit"]})
        self.assertEqual(plan["backend"], "mac")
        self.assertEqual(plan["hashrate_hs"], 1000)
        self.assertEqual(plan["start_args"]["capture"], "/tmp/owned.22000")
        self.assertEqual(plan["start_args"]["max_runtime"], 1800)
        self.assertEqual(plan["start_args"]["mask"], "?d" * 8)
        self.assertIn("partial", plan["coverage"])
        self.assertTrue(plan["plan_id"])

    def test_unknowns_do_not_launch_unbounded_brute_force_or_fabricate_eta(self):
        plan = self.advise(hints={})
        self.assertEqual(plan["start_args"]["phase_order"], ["wordlist", "rules"])
        self.assertIsNone(plan["eta_seconds"])
        self.assertIn("unknown", plan["eta"])

    def test_length_range_does_not_silently_become_maximum(self):
        plan = self.advise(hints={"length_min": 8, "length_max": 12, "charset": ["digit"]})
        self.assertNotIn("mask", plan["start_args"])
        self.assertIn("not exhaustive", plan["note"])

    def test_brand_does_not_override_known_shape_and_literals_stay_literal(self):
        plan = self.advise(hints={"brand": "Example", "length": 8, "charset": ["digit", "digit"],
                                 "prefix": "A?", "suffix": "Z"})
        self.assertEqual(plan["start_args"]["mask"], "A??" + "?d" * 5 + "Z")
        self.assertEqual(plan["keyspace"], 10 ** 5)

    def test_contradictory_hints_are_rejected(self):
        for hints in ({"length": 4}, {"length": 64}, {"length": True},
                      {"length_min": 12, "length_max": 8},
                      {"length": 8, "length_min": 10},
                      {"length": 8, "charset": ["digit"], "prefix": "A" * 9},
                      {"is_phone_th": True, "length": 8}):
            with self.subTest(hints=hints):
                self.assertIn("error", self.advise(hints=hints))

    def test_failed_backend_benchmark_does_not_produce_a_start_plan(self):
        with mock.patch.object(ap, "_crack_backend_setup", return_value=("hashcat", "", "words", "rules")), \
             mock.patch.object(ap, "_backend_hashrate", return_value=None), \
             mock.patch.object(ap, "_verified_crack_input", return_value=("/tmp/owned.22000", "a" * 64)):
            plan = json.loads(ap.wifi_crack(None, {"action": "advise", "capture": "/tmp/owned.22000"}))
        self.assertFalse(plan["backend_ready"])
        self.assertNotIn("start_args", plan)

    def test_plan_is_bound_to_capture_and_budget_choice(self):
        with mock.patch.object(ap, "_crack_backend_setup", return_value=("hashcat", "", "words", "rules")):
            self.assertIn("error", json.loads(ap.wifi_crack(None, {"action": "advise"})))
        self.assertEqual(self.advise(max_runtime=900)["start_args"]["max_runtime"], 900)
        self.assertEqual(self.advise(max_runtime=0)["start_args"]["max_runtime"], 0)
        self.assertIn("error", self.advise(max_runtime=-1))

    def test_password_with_colon_is_not_truncated(self):
        keys = ap._parse_show(["WPA*01*abc*001122334455*667788990011*54657374***:remember:this:part"])
        self.assertEqual(keys[0]["password"], "remember:this:part")

    def test_driver_really_stops_at_total_budget_and_keeps_artifacts_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake = base / "hashcat"
            fake.write_text("#!/bin/sh\ncase \"$*\" in *--show*) exit 0;; esac\nsleep 1\nexit 4\n")
            fake.chmod(0o755)
            cap = base / "owned.22000"
            cap.write_text("test fixture")
            job = base / "job"
            script = ap._crack_launch_script(str(job), str(cap), 1, 1,
                                             [("first", '\"$H\"'), ("second", '\"$H\"')],
                                             hashcat_bin=str(fake))
            # Run only the generated driver in the foreground; never launch a detached process.
            driver = script.split("<<'AUNDA_DRIVER_EOF'\n", 1)[1].split("\nAUNDA_DRIVER_EOF", 1)[0]
            job.mkdir(mode=0o700)
            subprocess.run(["bash", "-c", driver], check=True, timeout=5)
            self.assertEqual((job / "state").read_text().strip(), "budget_exhausted")
            self.assertNotIn("second", (job / "log").read_text())
            self.assertEqual((job / "log").stat().st_mode & 0o077, 0)


class HumanPlanGate(unittest.TestCase):
    def setUp(self):
        self.g = module("wifi_guard", "plugins/sith-guard/__init__.py")
        self.g.install_problem = lambda: ""
        self.g._set_label = lambda *a: None
        self.args = {"backend": "mac", "capture": "/tmp/owned.22000", "attack": "mask",
                     "mask": "?d" * 8, "max_runtime": 1800, "phase_runtime": 600}

    def turn(self, text, history=None):
        return self.g.on_pre_llm_call(session_id="wifi", user_message=text, conversation_history=history or [])

    def tool(self, action, **args):
        return self.g.on_pre_tool_call(tool_name="wifi_crack", session_id="wifi", args={"action": action, **args})

    def plan(self):
        self.turn("8 ตัว", [{"role": "assistant", "content": "รหัสผ่านมีกี่ตัวครับ?"}])
        revised = self.tool("advise", hints={"length": 8})
        self.assertIsNone(revised)
        self.g.on_post_tool_call(tool_name="wifi_crack", session_id="wifi", args={"action": "advise"},
                                 result=json.dumps({"plan_id": "a1b2c3d4", "start_args": self.args}))

    def confirm(self, text="เริ่มครับ", shown=True):
        self.turn(text, [{"role": "user", "content": "8 ตัว"},
                         {"role": "assistant", "content": "แผน a1b2c3d4: 30 นาที เริ่มไหมครับ?" if shown else "เริ่มไหมครับ?"}])

    def test_start_requires_advice_and_confirmation(self):
        self.turn("Hack WiFi")
        self.assertIsNone(self.tool("advise"))
        self.assertEqual(self.tool("start", **self.args)["action"], "block")
        self.plan()
        self.assertEqual(self.tool("start", **self.args)["action"], "block")
        self.confirm()
        self.assertIsNone(self.tool("start", **self.args))

    def test_unshown_plan_or_changed_instructions_do_not_approve(self):
        self.plan()
        self.confirm(shown=False)
        self.assertEqual(self.tool("start", **self.args)["action"], "block")
        self.confirm("เริ่ม แต่เปลี่ยนเป็นไม่จำกัดเวลา")
        self.assertEqual(self.tool("start", **self.args)["action"], "block")

    def test_capture_backend_mask_rules_and_budget_are_bound_to_confirmation(self):
        self.plan()
        self.confirm()
        for changes in ({"capture": "/tmp/other.22000"}, {"backend": "vm"}, {"mask": "?a" * 8},
                        {"max_runtime": 0}, {"rule": "/tmp/other.rule"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.tool("start", **{**self.args, **changes})["action"], "block")
        self.assertIsNone(self.tool("start", **self.args))

    def test_confirmation_is_one_shot_and_does_not_block_status_or_cancel(self):
        self.plan()
        self.confirm()
        self.g.on_post_tool_call(tool_name="wifi_crack", session_id="wifi", args={"action": "start"},
                                 result=json.dumps({"run_id": "abcdef123456", "state": "running"}))
        self.assertEqual(self.tool("start", **self.args)["action"], "block")
        self.assertIsNone(self.tool("status", run_id="abcdef123456"))
        self.assertIsNone(self.tool("cancel", run_id="abcdef123456"))

    def test_expired_or_rejected_plan_cannot_start(self):
        self.plan()
        self.confirm("ไม่อนุมัติ")
        self.assertEqual(self.tool("start", **self.args)["action"], "block")
        st = self.g._st("wifi")
        with mock.patch.object(self.g.time, "time", return_value=st["wifi_plan"]["created"] + 901):
            self.confirm()
            self.assertEqual(self.tool("start", **self.args)["action"], "block")


class DialogueFreedom(unittest.TestCase):
    def setUp(self):
        self.g = module("free_wifi_guard", "plugins/sith-guard/__init__.py")
        self.g.install_problem = lambda: ""
        self.g._set_label = lambda *a: None
        self.g.on_pre_llm_call(session_id="free", user_message="Hack WiFi", conversation_history=[])
        self.st = self.g._st("free")

    def ask(self, question="รหัสผ่านใช้ตัวเล็กกับเลขไหม", **kw):
        args = {"questions": [{"question": question, "choices": ["ใช่", "ไม่ทราบ"]}]}
        result = self.g.on_pre_tool_call(tool_name="clarify", session_id="free", args=args, **kw)
        self.assertEqual(result, {"action": "modify", "args": args})
        return args

    def test_old_pause_and_hold_state_never_blocks_questions_or_advice(self):
        self.st.update(wifi_ui_paused=True, wifi_hold=True, wifi_form={"paused": True}, wifi_ui_waiting="old", wifi_menu={"kind": "interview"})
        # Old in-memory dialog flags are ignored, including an obsolete interview menu.
        for _ in range(25):
            self.ask()
        args = {"action": "advise", "hints": {"length": 9, "charset": ["lower", "digit"]}, "max_runtime": 900}
        self.assertIsNone(self.g.on_pre_tool_call(tool_name="wifi_crack", session_id="free", args=args))
        self.assertEqual(args["hints"]["charset"], ["lower", "digit"])

    def test_cancel_timeout_and_partial_answer_do_not_create_dialog_locks(self):
        for outcome in ("cancelled", "timed_out", "undelivered", "submitted"):
            args = self.ask()
            self.g.on_post_tool_call(tool_name="clarify", session_id="free", args=args, result={"outcome": outcome, "responses": [{"question": args["questions"][0]["question"], "status": "unanswered", "user_response": None}]})
            self.ask()
        self.assertNotIn("wifi_ui_paused", self.st)
        self.assertNotIn("wifi_form", self.st)

    def plan(self):
        args = {"capture": "/tmp/proof.22000", "capture_sha256": "a" * 64, "backend": "mac", "capture_is_local": True, "max_runtime": 900}
        self.g.on_post_tool_call(tool_name="wifi_crack", session_id="free", args={"action": "advise"}, result={"plan_id": "abc123", "start_args": args})
        return args

    def confirm(self, answer, call_id="confirm-1"):
        menu = self.g.on_pre_tool_call(tool_name="clarify", session_id="free", args={"questions": [{"question": "เริ่มตามแผน abc123"}]}, tool_call_id=call_id)
        q = menu["args"]["questions"][0]["question"].strip()
        self.g.on_post_tool_call(tool_name="clarify", session_id="free", tool_call_id=call_id, result={"outcome": "submitted", "responses": [{"question": q, "status": "answered", "user_response": answer}]})

    def test_keep_or_cancel_revokes_execution_only_and_can_confirm_again(self):
        for answer in ("เก็บแผนไว้ก่อน", "ยกเลิก"):
            args = self.plan()
            self.confirm(answer)
            self.assertEqual(self.g.on_pre_tool_call(tool_name="wifi_crack", session_id="free", args={"action": "start", **args})["action"], "block")
            self.ask()
            self.confirm("เริ่มตามแผนนี้", "confirm-2")
            self.assertIsNone(self.g.on_pre_tool_call(tool_name="wifi_crack", session_id="free", args={"action": "start", **args}))
            self.assertEqual(self.g.on_pre_tool_call(tool_name="wifi_crack", session_id="free", args={"action": "start", **args, "max_runtime": 0})["action"], "block")

    def test_unrelated_and_late_results_cannot_consume_confirmation(self):
        self.plan()
        self.g.on_pre_tool_call(tool_name="clarify", session_id="free", args={"questions": [{"question": "เริ่มตามแผน abc123"}]}, tool_call_id="pending")
        q = self.st["wifi_menu"]["question"]
        self.g.on_post_tool_call(tool_name="clarify", session_id="free", tool_call_id="old", result={"outcome": "submitted", "responses": [{"question": q, "status": "answered", "user_response": "เริ่มตามแผนนี้"}]})
        self.assertFalse(self.st["wifi_approved"])
        self.assertIn("wifi_menu", self.st)

    def test_normal_form_is_not_replaced_or_reinterpreted(self):
        args = self.ask()
        data = {"outcome": "submitted", "responses": [{"question": args["questions"][0]["question"], "status": "answered", "user_response": "ตัวเล็ก+เลข"}]}
        self.g.on_post_tool_call(tool_name="clarify", session_id="free", args=args, result=data)
        self.assertIsNone(self.g.on_transform_tool_result(tool_name="clarify", session_id="free", result=data))
        self.assertNotIn("wifi_form", self.st)

    def test_other_workflow_question_limit_is_unchanged(self):
        self.st['wifi_active'] = False
        args = {'questions': [{'question': 'รูปแบบรายงาน?', 'choices': ['สั้น', 'ยาว']}]}
        self.assertIsNone(self.g.on_pre_tool_call(tool_name='clarify', session_id='free', args=args))
        self.assertEqual(self.g.on_pre_tool_call(tool_name='clarify', session_id='free', args=args)['action'], 'block')

    def test_old_chat_pause_errors_do_not_restore_dialog_locks(self):
        result = self.g.on_pre_llm_call(session_id='resumed', user_message='ทำต่อได้เลย', conversation_history=[
            {'role': 'tool', 'name': 'wifi_crack', 'content': '{"error":"previously cancelled; resume required"}'}])
        self.assertIn('locks have been REMOVED', result['context'])
        args = {'questions': [{'question': 'ต้องการปรับส่วนไหนครับ?'}]}
        self.assertEqual(self.g.on_pre_tool_call(tool_name='clarify', session_id='resumed', args=args), {'action': 'modify', 'args': args})

    def test_all_aps_remain_available_as_presentation_only(self):
        self.g.on_post_tool_call(tool_name="wifi_scan", session_id="free", result={"options": [{"essid": "lab", "bssid": f"00:11:22:33:44:{i:02x}"} for i in range(40)]})
        with mock.patch.object(self.g.wifi_form, "install_ap_picker", return_value=True):
            menu = self.g.on_pre_tool_call(tool_name="clarify", session_id="free", args={"questions": [{"question": "เลือก AP"}]})
        self.assertEqual(len(menu["args"]["questions"][0]["choices"]), 40)
        self.assertNotIn("wifi_ap_pending", self.st)


class WifiNativePicker(unittest.TestCase):
    def test_real_host_normalization_keeps_all_scan_choices_only(self):
        # Exercise the installed host's actual validator/result functions without importing
        # its tool registry, model stack or any credential/radio modules.
        import ast
        import types
        path = Path.home() / ".hermes/hermes-agent/tools/clarify_tool.py"
        if not path.is_file():
            self.skipTest("Hermes host source not installed")
        names = {"mark_recommended", "strip_recommended", "_normalize_questions", "_clean_answer", "_response_status", "_result"}
        tree = ast.parse(path.read_text())
        selected = [n for n in tree.body if isinstance(n, ast.Assign) or isinstance(n, ast.FunctionDef) and n.name in names]
        tree.body = [ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)] + selected
        host = types.SimpleNamespace()
        host.__dict__["json"] = json
        exec(compile(ast.fix_missing_locations(tree), str(path), "exec"), host.__dict__)
        form = module("picker_form", "plugins/sith-guard/wifi_interview.py")
        question, _ = form.ap_question([{"bssid": f"00:11:22:33:44:{i:02x}", "essid": "lab"} for i in range(80)])
        original_max = host.MAX_CHOICES
        form.install_ap_picker(host)
        form.install_ap_picker(host)  # plugin reload remains idempotent
        normalized, error = host._normalize_questions([question])
        self.assertIsNone(error)
        self.assertEqual(len(normalized[0]["choices_offered"]), 80)
        reply = json.loads(host._result(normalized, {"answers": {"q0": question["choices"][-1]}, "outcome": "submitted"}))
        self.assertEqual(reply["responses"][0]["user_response"], question["choices"][-1])
        normal, _ = host._normalize_questions([{"question": "ordinary", "choices": list("abcdefgh")}])
        self.assertEqual(len(normal[0]["choices"]), original_max)
        altered = {**question, "choices": question["choices"][:-1]}
        self.assertIsNotNone(host._normalize_questions([altered])[1])
        self.assertEqual(host.MAX_CHOICES, original_max)


if __name__ == "__main__":
    unittest.main()


class RegisteredWorkflowTests(unittest.TestCase):
    def test_registered_six_phase_optimization(self):
        import sys
        sys.path.insert(0, str(ROOT / 'scripts'))
        import verify_wifi_audit
        import verify_wifi_optimization
        result = verify_wifi_optimization.run(verify_wifi_audit)
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(set(result['phases']), {'scan_scope', 'capture', 'benchmark', 'hints', 'progress', 'evidence'})
        self.assertTrue(all(value.startswith('pass:') for value in result['phases'].values()))
