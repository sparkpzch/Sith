"""Offline regressions for remembered-password advice and human-confirmed Wi-Fi plans.

No radio, VM, hashcat, credentials or real password capture is used.
"""
import importlib.util
import json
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
    def advise(self, **args):
        with mock.patch.object(ap, "_crack_backend_setup", return_value=("hashcat", "", "words", "rules")), \
             mock.patch.object(ap, "_backend_hashrate", return_value=1000):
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
             mock.patch.object(ap, "_backend_hashrate", return_value=None):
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

    def complete_menu(self, unknown=False):
        self.assertEqual(self.tool("advise")["action"], "block")
        offered = self.g.on_pre_tool_call(tool_name="clarify", session_id="wifi", args={"questions": [
            {"question": "รหัสผ่าน Wi-Fi มีกี่ตัวครับ?"}]})
        self.assertEqual(offered["action"], "modify")
        responses = []
        for q in offered["args"]["questions"]:
            key = next(k for k, v in self.g.wifi_form.QUESTIONS.items() if v["question"] == q["question"])
            answer = {"length": "8 ตัว", "charset": ["ตัวเลข 0–9"], "budget": "30 นาที"}.get(key, "ไม่ทราบ")
            if unknown and key != "budget":
                answer = ["ไม่ทราบ"] if key == "charset" else "ไม่ทราบ"
            responses.append({"question": q["question"], "status": "answered", "user_response": answer})
        self.g.on_post_tool_call(tool_name="clarify", session_id="wifi", args=offered["args"],
                                 result=json.dumps({"outcome": "submitted", "responses": responses}))

    def plan(self):
        self.turn("8 ตัว", [{"role": "assistant", "content": "รหัสผ่านมีกี่ตัวครับ?"}])
        self.complete_menu()
        revised = self.tool("advise", hints={"length": 8})
        self.assertEqual(revised["action"], "modify")
        self.g.on_post_tool_call(tool_name="wifi_crack", session_id="wifi", args={"action": "advise"},
                                 result=json.dumps({"plan_id": "a1b2c3d4", "start_args": self.args}))

    def confirm(self, text="เริ่มครับ", shown=True):
        self.turn(text, [{"role": "user", "content": "8 ตัว"},
                         {"role": "assistant", "content": "แผน a1b2c3d4: 30 นาที เริ่มไหมครับ?" if shown else "เริ่มไหมครับ?"}])

    def test_start_requires_interview_advice_and_confirmation(self):
        self.turn("Hack WiFi")
        self.assertEqual(self.tool("advise")["action"], "block")
        self.assertEqual(self.tool("start", **self.args)["action"], "block")
        self.plan()
        self.assertEqual(self.tool("start", **self.args)["action"], "block")
        self.confirm()
        self.assertIsNone(self.tool("start", **self.args))

    def test_unknown_answer_completes_interview_without_guessing(self):
        self.turn("ไม่รู้ครับ")
        self.complete_menu(unknown=True)
        modified = self.tool("advise", hints={})
        self.assertEqual(modified["args"]["hints"], {})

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


class ArrowKeyInterview(unittest.TestCase):
    def setUp(self):
        self.g = module("wifi_menu_guard", "plugins/sith-guard/__init__.py")
        self.g.install_problem = lambda: ""
        self.g._set_label = lambda *a: None
        self.g.on_pre_llm_call(session_id="menus", user_message="Hack Wifi", conversation_history=[])
        self.st = self.g._st("menus")

    def menu(self, questions=None):
        return self.g.on_pre_tool_call(tool_name="clarify", session_id="menus", args={"questions": questions or [
            {"question": "รหัสผ่าน Wi-Fi มีกี่ตัวครับ?", "choices": ["8 ตัว"]}]})

    def reply(self, menu, values=None, outcome="submitted", only=None):
        values = values or {}
        responses = []
        for q in menu["args"]["questions"]:
            key = next((k for k, v in self.g.wifi_form.QUESTIONS.items() if v["question"] == q["question"]), "generic")
            raw = values.get(key, {"length": "8 ตัว", "charset": ["ตัวเลข 0–9"], "budget": "30 นาที"}.get(key, "ไม่ทราบ"))
            responses.append({"question": q["question"], "status": "unanswered" if only and key not in only else "answered",
                              "user_response": None if only and key not in only else raw})
        data = {"outcome": outcome, "responses": responses}
        self.g.on_post_tool_call(tool_name="clarify", session_id="menus", args=menu["args"], result=json.dumps(data))
        return data

    def prepare_plan(self):
        self.reply(self.menu())
        self.start = {"capture": "/tmp/fixture.22000", "backend": "mac", "attack": "mask", "mask": "?d" * 8,
                      "max_runtime": 1800, "phase_runtime": 600}
        self.g.on_post_tool_call(tool_name="wifi_crack", session_id="menus", args={"action": "advise"},
                                 result={"plan_id": "deadbeef", "start_args": self.start, "eta": "~1h"})
        return self.menu([{"question": "เริ่มตามแผน deadbeef ไหมครับ?", "choices": ["เริ่ม", "หยุด"]}])

    def test_native_form_has_all_remaining_fields_and_supported_limits(self):
        self.st["clarify"], self.st["choice"] = 1, "claude"  # old coding guard used to stop the next Wi-Fi question
        menu = self.menu()
        self.assertEqual(menu["action"], "modify")
        self.assertEqual(len(menu["args"]["questions"]), 5)
        for question in menu["args"]["questions"]:
            self.assertLessEqual(len(question["choices"]), 4)
        self.assertTrue(menu["args"]["questions"][1]["multi_select"])

    def test_completed_form_supplies_exact_answers_and_budget_without_another_chat_message(self):
        data = self.reply(self.menu(), {"prefix": "Demo", "suffix": "19", "budget": "15 นาที"})
        self.assertTrue(self.st["wifi_interview"])
        changed = self.g.on_pre_tool_call(tool_name="wifi_crack", session_id="menus", args={
            "action": "advise", "capture": "/tmp/fixture.22000", "hints": {"length": 63}, "max_runtime": 0})
        self.assertEqual(changed["args"]["hints"], {"length": 8, "charset": ["digit"], "prefix": "Demo", "suffix": "19"})
        self.assertEqual(changed["args"]["max_runtime"], 900)
        transformed = json.loads(self.g.on_transform_tool_result(tool_name="clarify", session_id="menus", result=data))
        self.assertIn("Continue", transformed["sith_workflow_next"])
        self.assertNotIn("เริ่ม", transformed.get("user_response", ""))

    def test_first_answer_does_not_finish_the_interview_and_is_not_asked_again(self):
        self.reply(self.menu(), only={"length"})
        self.assertFalse(self.st["wifi_interview"])
        remaining = self.menu()["args"]["questions"]
        self.assertEqual(len(remaining), 4)
        self.assertNotIn(self.g.wifi_form.QUESTIONS["length"]["question"], [q["question"] for q in remaining])

    def test_cancel_preserves_partial_answers_and_waits_for_explicit_resume(self):
        self.reply(self.menu(), only={"length"}, outcome="cancelled")
        self.assertEqual(self.menu()["action"], "block")
        self.assertFalse(self.st["wifi_interview"])
        self.g.on_pre_llm_call(session_id="menus", user_message="ต่อ", conversation_history=[])
        self.assertEqual(len(self.menu()["args"]["questions"]), 4)

    def test_unknown_and_skipped_fields_are_not_invented(self):
        menu = self.menu()
        data = {"outcome": "submitted", "responses": [
            {"question": q["question"], "status": "skipped", "user_response": None}
            for q in menu["args"]["questions"]]}
        self.g.on_post_tool_call(tool_name="clarify", session_id="menus", args=menu["args"], result=data)
        self.assertTrue(self.st["wifi_interview"])
        self.assertEqual(self.g.wifi_form.advice(self.st["wifi_form"]), {"hints": {}, "max_runtime": 1800})
        self.assertFalse(self.st.get("wifi_approved", False))

    def test_invalid_answer_reasks_only_the_invalid_field(self):
        self.reply(self.menu(), {"length": "4 ตัว"})
        self.assertFalse(self.st["wifi_interview"])
        menu = self.menu()
        self.assertEqual(len(menu["args"]["questions"]), 1)
        self.assertEqual(menu["args"]["questions"][0]["question"], self.g.wifi_form.QUESTIONS["length"]["question"])

    def test_preprovided_range_is_preserved_not_reduced_to_maximum(self):
        self.st["wifi_user_message"] = 'รหัส Wi-Fi 8-12 ตัว ตัวเลขล้วน'
        self.menu()
        self.assertEqual(self.g.wifi_form.advice(self.st["wifi_form"])["hints"], {
            "length_min": 8, "length_max": 12, "charset": ["digit"]})

    def test_distinct_wifi_menus_can_follow_a_human_answer_in_one_turn(self):
        first = self.menu([{"question": "เลือก AP ครับ", "choices": ["Lab", "Cancel"]}])
        self.reply(first, {"generic": "Lab"})
        second = self.menu([{"question": "เลือกวิธี capture ครับ", "choices": ["Passive", "Cancel"]}])
        self.assertEqual(second["action"], "modify")
        self.reply(second, {"generic": "Passive"})
        self.assertEqual(self.menu(first["args"]["questions"])["action"], "block")

    def test_native_plan_confirmation_starts_without_a_second_typed_confirmation(self):
        menu = self.prepare_plan()
        self.assertIn("deadbeef", menu["args"]["questions"][0]["question"])
        self.assertIn("1800", menu["args"]["questions"][0]["question"])
        self.assertEqual(self.g.on_pre_tool_call(tool_name="wifi_crack", session_id="menus",
                                               args={"action": "start", **self.start})["action"], "block")
        data = self.reply(menu, {"generic": "เริ่มตามแผนนี้"})
        self.assertTrue(self.st["wifi_approved"])
        self.assertIsNone(self.g.on_pre_tool_call(tool_name="wifi_crack", session_id="menus",
                                                args={"action": "start", **self.start}))
        next_step = json.loads(self.g.on_transform_tool_result(tool_name="clarify", session_id="menus", result=data))["sith_workflow_next"]
        self.assertIn("do not ask", next_step)

    def test_plan_cancel_timeout_or_keep_does_not_restart_the_plan(self):
        for answer, outcome in (("ยกเลิก", "submitted"), ("เก็บแผนไว้ก่อน", "submitted"), ("เริ่มตามแผนนี้", "timed_out")):
            with self.subTest(answer=answer, outcome=outcome):
                self.setUp()
                menu = self.prepare_plan()
                self.reply(menu, {"generic": answer}, outcome=outcome)
                self.assertFalse(self.st["wifi_approved"])
                self.assertEqual(self.g.on_pre_tool_call(tool_name="wifi_crack", session_id="menus", args={"action": "advise"})["action"], "block")

    def test_parallel_native_questionnaires_are_blocked_until_human_answers(self):
        menu = self.menu()
        self.assertEqual(menu["action"], "modify")
        self.assertEqual(self.menu()["action"], "block")
        self.reply(menu)
        self.assertTrue(self.st["wifi_interview"])

    def test_non_wifi_clarify_loop_guard_stays_in_place(self):
        self.st["wifi_active"] = False
        question = {"questions": [{"question": "รูปแบบรายงาน?", "choices": ["สั้น", "ยาว"]}]}
        self.assertIsNone(self.g.on_pre_tool_call(tool_name="clarify", session_id="menus", args=question))
        self.assertEqual(self.g.on_pre_tool_call(tool_name="clarify", session_id="menus", args=question)["action"], "block")


if __name__ == "__main__":
    unittest.main()
