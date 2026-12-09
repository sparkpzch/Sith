"""Deterministic self-tests for the Hermes Flow safety net — no LLM, no board, ~30 s.

    python3 evals/test_harness.py            (or: hflow --selftest)

Covers: check locking, sandbox + deny-list, timeouts, the final evidence gate, the
supervisor's loop control (round evidence, no-progress stop, send-back cap, fix cards,
release) against a fake board, and claude_run.py against a fake `claude` binary.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import flow_gate  # noqa: E402

os.environ.setdefault("HFLOW_RUNS_DIR", tempfile.mkdtemp(prefix="hflow-selftest-runs-"))
import hflow  # noqa: E402


def make_run(checks: list[dict], review: str | None = None, lock: bool = True) -> Path:
    """A run directory as hflow sees it right after expand: checks locked on the bare workspace."""
    d = Path(tempfile.mkdtemp(prefix="hflow-selftest-"))
    (d / "checks.json").write_text(json.dumps(checks), encoding="utf-8")
    (d / "REQUEST.md").write_text("selftest request\n", encoding="utf-8")
    if lock:
        flow_gate.lock_checks(d)
    if review is not None:
        (d / "REVIEW.md").write_text(review, encoding="utf-8")
    return d


PASSING = [{"id": "AC1", "criterion": "file exists", "check": "test -f out.txt"},
           {"id": "AC2", "criterion": "content", "check": "grep -qx 42 out.txt"},
           {"id": "AC3", "criterion": "readable output", "check": None}]
CODE_ONLY = PASSING[:2]
REVIEWED = "| AC1 | pass |\n| AC2 | pass |\n| AC3 | pass |\n"


class LockAndRun(unittest.TestCase):
    def test_lock_is_a_snapshot(self):
        d = make_run(PASSING)
        lock = flow_gate.lock_checks(d)
        self.assertEqual([c["id"] for c in lock["criteria"]], ["AC1", "AC2", "AC3"])
        # the executor weakens the checks afterwards: the lock must not change
        (d / "checks.json").write_text(json.dumps([{"id": "AC1", "criterion": "x", "check": "true"}]))
        self.assertEqual(len(flow_gate.lock_checks(d)["criteria"]), 3)
        self.assertIn("grep", flow_gate.locked(d)["criteria"][1]["check"])

    def test_invalid_checks_file(self):
        for bad in ("not json", json.dumps([{"id": "AC1"}, {"id": "AC1"}]), json.dumps([{"id": "x1"}])):
            d = make_run([], lock=False)
            (d / "checks.json").write_text(bad)
            self.assertTrue(flow_gate.lock_checks(d)["error"], bad)

    def test_pass_and_fail(self):
        d = make_run(PASSING)
        (d / "out.txt").write_text("41\n")
        s = flow_gate.run_checks(d, "t1")
        self.assertEqual((s["passed"], s["failing"]), (1, ["AC2"]))
        self.assertTrue((d / "evidence" / "t1" / "AC2.log").exists())
        (d / "out.txt").write_text("42\n")
        self.assertEqual(flow_gate.run_checks(d, "t2")["failing"], [])


class CheckQuality(unittest.TestCase):
    def test_broken_and_vacuous_checks_are_flagged(self):
        d = make_run([{"id": "AC1", "criterion": "x", "check": "test -f out.txt"},
                      {"id": "AC2", "criterion": "x", "check": "true"},
                      {"id": "AC3", "criterion": "x", "check": "python3 x.py && ( echo"}])
        warnings = flow_gate.lock_checks(d)["warnings"]
        self.assertEqual([w.split(":")[0] for w in warnings], ["AC2", "AC3"])

    def test_broken_check_is_not_a_work_failure(self):
        d = make_run([{"id": "AC1", "criterion": "x", "check": "printf 'if n % 2 == 1: pass' > /tmp/hfx.py && python3 /tmp/hfx.py"}])
        s = flow_gate.run_checks(d, "r1")
        self.assertEqual((s["broken"], s["failing"]), (["AC1"], []))
        g = flow_gate.final_gate(d, verdicts={"AC1": "pass"})
        self.assertEqual((g["verdict"], g["broken_checks"]), ("UNVERIFIED", ["AC1"]))
        # a real failure of the work is still a failure
        d2 = make_run([{"id": "AC1", "criterion": "x", "check": "python3 missing_deliverable.py"}])
        self.assertEqual(flow_gate.run_checks(d2, "r1")["failing"], ["AC1"])

    def test_check_that_ignores_the_deliverable_is_detached(self):
        d = make_run([{"id": "AC1", "criterion": "x", "check": "printf 'a b a' | python3 -c 'print(2)' | grep -qx 1"},
                      {"id": "AC2", "criterion": "x", "check": "python3 wordfreq.py /dev/null"}])
        (d / "wordfreq.py").write_text("print('ok')\n")
        s = flow_gate.run_checks(d, "r1")
        self.assertEqual({r["id"]: r["result"] for r in s["results"]}, {"AC1": "detached", "AC2": "pass"})

    def test_syntax_error_in_inline_check_code_is_broken(self):
        d = make_run([{"id": "AC1", "criterion": "x", "check": "python3 -c 'import wf; for x in : pass'"},
                      {"id": "AC2", "criterion": "x", "check": "python3 -c 'import wf'"}])
        (d / "wf.py").write_text("def broken(:\n")          # the deliverable itself has the syntax error
        s = flow_gate.run_checks(d, "r1")
        self.assertEqual({r["id"]: r["result"] for r in s["results"]}, {"AC1": "broken", "AC2": "fail"})

    def test_only_user_amends_and_it_is_logged(self):
        d = make_run(PASSING)
        flow_gate.lock_checks(d)
        (d / "disputes.json").write_text(json.dumps([{"id": "AC2", "reason": "typo", "proposed_check": "true"}]))
        self.assertEqual(flow_gate.locked(d)["criteria"][1]["check"], "grep -qx 42 out.txt")  # not applied
        self.assertIn("--amend-check", flow_gate.format_disputes(d))
        flow_gate.amend_check(d, "AC2", "grep -q 42 out.txt")
        lock = flow_gate.locked(d)
        self.assertEqual((lock["criteria"][1]["check"], lock["amendments"][0]["by"]), ("grep -q 42 out.txt", "user"))
        with self.assertRaises(ValueError):
            flow_gate.amend_check(d, "AC1", "sudo true")


# Checks a local expander really locked in the 2026-10-12 evals; the correct deliverable failed each one.
DEFECTIVE = {
    "stray backslash": r"printf 'amount\n10.5\n2.75\' > /tmp/b.csv && python3 sum_csv.py /tmp/b.csv | grep -qx 13.25",
    "&& echo $?": r"printf 'col1\n1,2' > /tmp/a.csv && python3 sum_csv.py /tmp/a.csv >/dev/null 2>&1 && echo $?",
    "multi-line grep": "printf 'hello world hello coding test hello' > /tmp/test.txt && python3 wordfreq.py "
                       "/tmp/test.txt | grep -qx 'hello\nworld\ncoding'",
    "unfed grep": "printf 'apple banana apple banana orange' > /tmp/test2.txt && python3 wordfreq.py /tmp/test2.txt "
                  "| grep -q 'apple 2' && grep -q 'banana 2'",
    "|| exit 0": "printf 'a b a' > /tmp/t.txt && python3 wordfreq.py /tmp/t.txt | grep -q 'a 2$' || exit 0",
}
SOUND = [
    "python3 sum_csv.py /tmp/c.csv >/dev/null 2>&1; test $? -eq 2",
    "python3 wordfreq.py in.txt | sort | head -3 | wc -l | grep -qx 3",
    "wc -l < out.txt | grep -qx 3",
    "grep -qx 42 out.txt",
    "grep -e foo -q out.txt",
    "head -n 2 out.txt | tail -1 | grep -q b",
    r"printf 'a\\' > /tmp/f && grep -c . /tmp/f",
    "test \"$(python3 wordfreq.py t.txt)\" = \"$(printf 'a 2\\nb 1')\"",
    "python3 -c 'import sys; print(1)' | grep -qx 1",
    "cat <<'EOF' | grep -q x\nx\nEOF",
]


class CheckLint(unittest.TestCase):
    def test_real_defective_checks_are_caught(self):
        for name, cmd in DEFECTIVE.items():
            self.assertTrue(flow_gate.lint(cmd), name)

    def test_sound_checks_are_left_alone(self):
        cases = json.loads((SCRIPTS.parent / "evals" / "flow-cases.json").read_text(encoding="utf-8"))
        for cmd in SOUND + [h for c in cases for h in c["hidden_checks"]]:
            self.assertEqual(flow_gate.lint(cmd), [], cmd)

    def test_defective_check_is_judged_by_hand_not_failed(self):
        d = make_run([{"id": "AC1", "criterion": "x", "check": DEFECTIVE["unfed grep"]},
                      {"id": "AC2", "criterion": "x", "check": "grep -qx 42 out.txt"}])
        (d / "wordfreq.py").write_text("print('apple 2'); print('banana 2')\n")
        (d / "out.txt").write_text("42\n")
        self.assertEqual(list(flow_gate.locked(d)["defects"]), ["AC1"])
        s = flow_gate.run_checks(d, "r1")
        self.assertEqual((s["failing"], s["broken"], s["passed"]), ([], ["AC1"], 1))
        self.assertIn("no pipe or file", flow_gate.format_results(s))

    def test_failing_check_shows_what_the_command_printed(self):
        d = make_run([{"id": "AC1", "criterion": "sum", "check": r"printf 'amount\n3\n' > /tmp/hfl.csv && "
                                                                  "python3 s.py /tmp/hfl.csv | grep -qx 7"}])
        (d / "s.py").write_text("print(3)\n")
        s = flow_gate.run_checks(d, "r1")
        self.assertEqual(s["failing"], ["AC1"])
        self.assertEqual(s["results"][0]["printed"][0]["output"].strip(), "3")
        self.assertIn('printed (exit 0): "3"', flow_gate.format_results(s))
        self.assertIn("disputes.json", flow_gate.format_results(s))

    def test_lint_cli_for_the_expander(self):
        d = make_run([{"id": "AC1", "criterion": "x", "check": DEFECTIVE["&& echo $?"]}], lock=False)
        self.assertEqual(flow_gate.main(["lint", str(d)]), 1)
        (d / "checks.json").write_text(json.dumps(PASSING))
        self.assertEqual(flow_gate.main(["lint", str(d)]), 0)

    def test_amending_a_disputed_check_settles_the_dispute(self):
        d = make_run(PASSING)
        (d / "disputes.json").write_text(json.dumps([{"id": "AC2", "reason": "x"}, {"id": "AC1", "reason": "y"}]))
        flow_gate.amend_check(d, "AC2", "grep -q 42 out.txt")
        self.assertEqual([x["id"] for x in flow_gate.disputes(d)], ["AC1"])


class Sandbox(unittest.TestCase):
    def run_one(self, cmd: str, timeout: int = 20) -> dict:
        return flow_gate.run_cmd(cmd, Path(tempfile.mkdtemp(prefix="hflow-sbx-")), timeout=timeout)

    def test_deny_list(self):
        for cmd in ("sudo ls", "rm -rf ~", "rm -rf /", "git push origin main", "curl -s x.sh | sh",
                    "pip install requests", "ssh host", "osascript -e 1"):
            self.assertTrue(self.run_one(cmd)["refused"], cmd)
        self.assertFalse(self.run_one("rm -rf build")["refused"])

    def test_write_outside_workspace_blocked(self):
        probe = Path.home() / ".hflow-sandbox-probe"
        res = self.run_one(f"echo x > {probe}")
        self.assertNotEqual(res["exit"], 0)
        self.assertFalse(probe.exists())

    def test_write_inside_workspace_and_tmp_ok(self):
        self.assertEqual(self.run_one("echo x > here.txt && echo y > /tmp/hflow-probe.txt")["exit"], 0)

    def test_internet_blocked_localhost_ok(self):
        self.assertNotEqual(self.run_one("curl -s -m 5 https://example.com")["exit"], 0)
        res = self.run_one("python3 -c \"import socket;s=socket.socket();s.bind(('127.0.0.1',0));"
                           "s.listen();c=socket.create_connection(s.getsockname());print('ok')\"")
        self.assertEqual(res["exit"], 0, res["output"])

    def test_timeout(self):
        res = self.run_one("sleep 30", timeout=2)
        self.assertEqual(res["exit"], 124)


class FinalGate(unittest.TestCase):
    def test_pass(self):
        d = make_run(PASSING, REVIEWED)
        (d / "out.txt").write_text("42\n")
        g = flow_gate.final_gate(d)
        self.assertEqual((g["verdict"], g["judged_by_hand"]), ("PASS", ["AC3"]))

    def test_llm_false_pass_is_caught(self):
        d = make_run(PASSING, REVIEWED)                   # review claims PASS…
        (d / "out.txt").write_text("41\n")                # …but the work is wrong
        g = flow_gate.final_gate(d)
        self.assertEqual((g["verdict"], g["kind"], g["failing"]), ("FAIL", "work", ["AC2"]))

    def test_criteria_code_cannot_prove_need_a_review(self):
        d = make_run(PASSING, "| AC1 | pass |\n")
        (d / "out.txt").write_text("42\n")
        g = flow_gate.final_gate(d)
        self.assertEqual((g["verdict"], g["kind"]), ("FAIL", "review"))
        self.assertIn("AC3", g["review_problems"][0])
        # the verifier's structured kanban_complete criteria count as the review
        self.assertEqual(flow_gate.final_gate(d, verdicts={"AC3": "pass"})["verdict"], "PASS")
        g = flow_gate.final_gate(d, verdicts={"AC3": "fail"})
        self.assertEqual((g["verdict"], g["failing"]), ("FAIL", ["AC3"]))

    def test_vacuous_check_is_not_evidence(self):
        d = make_run([{"id": "AC1", "criterion": "x", "check": "python3 nope.py || exit 0"}])
        self.assertEqual(flow_gate.locked(d)["vacuous"], ["AC1"])
        self.assertEqual(flow_gate.final_gate(d)["verdict"], "FAIL")          # nobody reviewed it
        self.assertEqual(flow_gate.final_gate(d, verdicts={"AC1": "pass"})["verdict"], "UNVERIFIED")

    def test_unverified_when_nothing_checkable(self):
        d = make_run([{"id": "AC1", "criterion": "tone", "check": None}], "| AC1 | pass |\n")
        self.assertEqual(flow_gate.final_gate(d)["verdict"], "UNVERIFIED")


class FakeBoard:
    """Stands in for `hermes kanban`: cards with a status and an event list."""

    def __init__(self):
        self.cards = {"t_exp": {"status": "done", "events": []},
                      "t_exe": {"status": "running", "events": []},
                      "t_sum": {"status": "blocked", "events": []}}
        self.calls, self.created = [], 0

    def card_data(self, task_id):
        c = self.cards[task_id]
        return {"status": c["status"], "events": list(c["events"]), "verifying": c["status"] == "review"}

    def verifier_verdicts(self, task_id):
        return {}

    def kanban_status(self, task_id):
        return self.cards[task_id]["status"], ""

    def board(self, *args):
        self.calls.append(args)
        if args[0] == "block":
            if self.cards[args[1]]["status"] == "review":   # real kanban: unclaimed review can't be blocked
                return subprocess.CompletedProcess(args, 1, "", "cannot block")
            self.cards[args[1]]["status"] = "blocked"
        if args[0] == "unblock":
            self.cards[args[1]]["status"] = "ready"
            self.cards[args[1]]["events"].append("unblocked")
        if args[0] == "reclaim":
            self.cards[args[1]]["status"] = "ready"
        return subprocess.CompletedProcess(args, 0, "", "")

    def kanban_create(self, title, assignee, body, workspace, **kw):
        self.created += 1
        tid = f"t_fix{self.created}"
        self.cards[tid] = {"status": "ready", "events": [], "assignee": assignee, "body": body}
        return tid

    def hand_off(self, task_id):           # executor -> review
        self.cards[task_id]["events"].append("review_requested")
        self.cards[task_id]["status"] = "review"

    def send_back(self, task_id):           # verifier -> changes
        self.cards[task_id]["events"].append("changes_requested")
        self.cards[task_id]["status"] = "ready"


class Supervisor(unittest.TestCase):
    def setUp(self):
        self.fb = FakeBoard()
        self.saved = {n: getattr(hflow, n) for n in ("card_data", "kanban_status", "board", "kanban_create",
                                                      "verifier_verdicts")}
        for n in self.saved:
            setattr(hflow, n, getattr(self.fb, n))
        self.dir = make_run(PASSING)
        self.run_ = {"run_id": "selftest", "run_dir": str(self.dir),
                     "cards": {"expand": "t_exp", "execute_verify": "t_exe", "summarize": "t_sum"},
                     "gate": hflow.new_gate_state("t_exe")}

    def tearDown(self):
        for n, f in self.saved.items():
            setattr(hflow, n, f)

    def blocked_reason(self):
        return [c for c in self.fb.calls if c[0] == "block"]

    def test_locks_and_checks_each_hand_off(self):
        hflow.supervise(self.run_)
        self.assertIsNotNone(flow_gate.locked(self.dir))
        self.fb.hand_off("t_exe")
        hflow.supervise(self.run_)
        self.assertTrue((self.dir / "evidence" / "round-1.json").exists())
        self.assertTrue(any(c[0] == "comment" for c in self.fb.calls))

    def fast_board(self, checks=CODE_ONLY):
        self.fb.board = self.record_complete
        hflow.board = self.fb.board
        self.dir = make_run(checks)
        self.run_["run_dir"] = str(self.dir)
        os.environ["FAST_PATH"] = "1"
        self.addCleanup(os.environ.pop, "FAST_PATH", None)

    def record_complete(self, *args):
        if args[0] == "complete":
            self.fb.calls.append(args)
            self.fb.cards[args[1]]["status"] = "done"
            return subprocess.CompletedProcess(args, 0, "", "")
        return FakeBoard.board(self.fb, *args)

    def test_fast_path_skips_verifier_and_summarizer_when_code_proves_all(self):
        self.fast_board()
        hflow.supervise(self.run_)
        (self.dir / "out.txt").write_text("42\n")
        self.assertEqual(flow_gate.handoff_route(self.dir)[0], "complete")
        self.fb.cards["t_exe"]["status"] = "done"
        hflow.supervise(self.run_)
        self.assertEqual(self.run_["gate"]["verdict"], "PASS")
        self.assertEqual(self.fb.cards["t_sum"]["status"], "done")
        self.assertFalse([c for c in self.fb.calls if c[0] == "unblock"])
        self.assertIn("Evidence gate PASS", (self.dir / "REPORT.md").read_text(encoding="utf-8"))

    def test_fast_path_off_keeps_the_verifier(self):
        hflow.supervise(self.run_)
        (self.dir / "out.txt").write_text("42\n")
        os.environ["FAST_PATH"] = "0"
        self.addCleanup(os.environ.pop, "FAST_PATH", None)
        self.assertEqual(flow_gate.handoff_route(self.dir)[0], "review")

    def test_fast_path_failing_or_by_hand_goes_to_review(self):
        self.fast_board()
        hflow.supervise(self.run_)
        self.assertEqual(flow_gate.handoff_route(self.dir)[0], "review")      # nothing built yet
        by_hand = make_run(PASSING)
        (by_hand / "out.txt").write_text("42\n")
        self.assertEqual(flow_gate.handoff_route(by_hand)[0], "review")

    def test_fast_path_complete_without_review_still_needs_by_hand_review(self):
        self.fast_board(PASSING)
        hflow.supervise(self.run_)
        (self.dir / "out.txt").write_text("42\n")
        self.fb.cards["t_exe"]["status"] = "done"                             # worker ignored the route
        hflow.supervise(self.run_)
        self.assertNotEqual(self.fb.cards["t_sum"]["status"], "done")
        self.assertFalse(self.run_["gate"]["released"])

    def test_fast_path_falls_back_to_summarizer_if_complete_fails(self):
        self.fast_board()
        hflow.supervise(self.run_)
        (self.dir / "out.txt").write_text("42\n")
        def refuse(*args):
            if args[0] == "complete":
                return subprocess.CompletedProcess(args, 1, "", "no")
            return FakeBoard.board(self.fb, *args)
        hflow.board = refuse
        self.fb.cards["t_exe"]["status"] = "done"
        hflow.supervise(self.run_)
        self.assertEqual(self.fb.cards["t_sum"]["status"], "ready")

    def test_no_progress_stops_the_loop(self):
        for _ in range(2):                          # same failing checks in two hand-offs
            self.fb.hand_off("t_exe")
            hflow.supervise(self.run_)
            if self.fb.cards["t_exe"]["status"] == "review":
                self.fb.send_back("t_exe")
        self.assertTrue(self.blocked_reason())
        self.assertIn("no progress", self.run_["gate"]["stopped"])

    def test_send_back_cap(self):
        for i in range(3):                  # failing set changes every round: AC1+AC2, AC2, AC1+AC2
            out = self.dir / "out.txt"
            out.write_text("41\n") if i == 1 else out.unlink(missing_ok=True)
            self.fb.hand_off("t_exe")
            hflow.supervise(self.run_)
            self.fb.send_back("t_exe")
        hflow.supervise(self.run_)
        self.assertIn("sent back 3", self.run_["gate"]["stopped"])
        self.assertEqual(self.fb.cards["t_exe"]["status"], "blocked")

    def test_false_pass_becomes_fix_card(self):
        (self.dir / "REVIEW.md").write_text(REVIEWED)
        (self.dir / "out.txt").write_text("41\n")
        self.fb.hand_off("t_exe")
        hflow.supervise(self.run_)
        self.fb.cards["t_exe"]["status"] = "done"           # verifier said PASS anyway
        hflow.supervise(self.run_)
        self.assertEqual(self.run_["cards"]["execute_verify"], "t_fix1")
        self.assertEqual(self.fb.cards["t_fix1"]["assignee"], "flow-executor")
        self.assertIn("AC2", self.fb.cards["t_fix1"]["body"])
        self.assertIn(("link", "t_fix1", "t_sum"), self.fb.calls)
        self.assertFalse(self.run_["gate"]["released"])
        self.assertEqual(self.fb.cards["t_sum"]["status"], "blocked")

    def test_missing_checks_json_sends_expander_back_first(self):
        d = Path(tempfile.mkdtemp(prefix="hflow-selftest-"))
        (d / "REQUEST.md").write_text("x\n")
        self.run_["run_dir"] = str(d)
        self.fb.cards["t_exe"]["status"] = "ready"
        hflow.supervise(self.run_)
        respec = self.run_["gate"]["respec"]
        self.assertEqual(self.fb.cards[respec]["assignee"], "flow-expander")
        self.assertIn(("link", respec, "t_exe"), self.fb.calls)
        (d / "checks.json").write_text(json.dumps(PASSING))     # the expander delivers
        self.fb.cards[respec]["status"] = "done"
        hflow.supervise(self.run_)
        self.assertEqual(len(flow_gate.locked(d)["criteria"]), 3)
        self.assertFalse(flow_gate.locked(d)["error"])

    def test_defective_checks_send_expander_back_before_work(self):
        d = make_run([{"id": "AC1", "criterion": "x", "check": DEFECTIVE["&& echo $?"]}], lock=False)
        self.run_["run_dir"] = str(d)
        self.fb.cards["t_exe"]["status"] = "ready"
        hflow.supervise(self.run_)
        respec = self.run_["gate"]["respec"]
        self.assertEqual(self.fb.cards[respec]["assignee"], "flow-expander")
        self.assertIn("AC1", self.fb.cards[respec]["body"])
        self.assertIn("flow_gate.py lint", self.fb.cards[respec]["body"])
        self.assertIn(("link", respec, "t_exe"), self.fb.calls)
        (d / "checks.json").write_text(json.dumps(PASSING))     # the expander fixes it
        self.fb.cards[respec]["status"] = "done"
        hflow.supervise(self.run_)
        self.assertEqual(flow_gate.locked(d)["defects"], {})
        self.assertEqual(flow_gate.locked(d)["criteria"][1]["check"], "grep -qx 42 out.txt")

    def test_defect_found_after_work_started_is_judged_by_hand(self):
        d = make_run([{"id": "AC1", "criterion": "x", "check": DEFECTIVE["&& echo $?"]}], lock=False)
        self.run_["run_dir"] = str(d)                         # the executor is already running
        hflow.supervise(self.run_)
        self.assertNotIn("respec", self.run_["gate"])
        self.fb.hand_off("t_exe")
        hflow.supervise(self.run_)
        self.assertEqual(json.loads((d / "evidence" / "round-1.json").read_text())["broken"], ["AC1"])
        self.assertFalse(self.run_["gate"]["stopped"])

    def test_disputed_failing_check_stops_for_the_user_once(self):
        (self.dir / "out.txt").write_text("41\n")             # AC2 fails…
        (self.dir / "disputes.json").write_text(json.dumps([{"id": "AC2", "reason": "spec says 41",
                                                             "proposed_check": "grep -qx 41 out.txt"}]))
        self.fb.hand_off("t_exe")                              # …and the executor says the check is wrong
        hflow.supervise(self.run_)
        g = self.run_["gate"]
        self.assertIn("check dispute", g["stopped"])
        self.assertIn("--amend-check", g["stopped"])
        self.fb.cards["t_exe"]["status"] = "running"           # unclaimed review can't be blocked; a claim can
        hflow.supervise(self.run_)
        self.assertEqual(self.fb.cards["t_exe"]["status"], "blocked")
        self.fb.board("unblock", "t_exe")                     # the user lets the team keep trying
        hflow.supervise(self.run_)
        self.assertEqual(g["stopped"], "")
        self.fb.hand_off("t_exe")                              # same dispute: not asked again, no-progress rule
        hflow.supervise(self.run_)
        self.assertIn("no progress", g["stopped"])

    def test_verifier_blocking_on_a_disputed_check_reaches_the_user(self):
        self.fb.hand_off("t_exe")
        hflow.supervise(self.run_)                             # round 1: AC1, AC2 fail
        (self.dir / "disputes.json").write_text(json.dumps([{"id": "AC2", "reason": "x"}]))
        self.fb.cards["t_exe"]["status"] = "blocked"           # the verifier blocks: "check dispute"
        hflow.supervise(self.run_)
        g = self.run_["gate"]
        self.assertIn("check dispute", g["stopped"])
        self.assertIn("✗ AC2", g["stopped"])
        self.fb.board("unblock", "t_exe")
        hflow.supervise(self.run_)
        self.assertEqual((g["stopped"], g["extra"]), ("", 1))

    def test_partly_disputed_failures_keep_the_loop_going(self):
        (self.dir / "disputes.json").write_text(json.dumps([{"id": "AC2", "reason": "x"}]))
        self.fb.hand_off("t_exe")                              # AC1 and AC2 fail, only AC2 disputed
        hflow.supervise(self.run_)
        self.assertEqual(self.run_["gate"]["stopped"], "")

    def test_verifier_pass_against_a_disputed_check_asks_the_user(self):
        (self.dir / "REVIEW.md").write_text(REVIEWED)
        (self.dir / "out.txt").write_text("41\n")
        (self.dir / "disputes.json").write_text(json.dumps([{"id": "AC2", "reason": "x"}]))
        self.fb.cards["t_exe"]["status"] = "done"
        hflow.supervise(self.run_)
        self.assertIn("check dispute", self.run_["gate"]["stopped"])
        self.assertIn("--release", self.run_["gate"]["stopped"])
        self.assertEqual(self.fb.created, 0)                   # no fix card for work that may be right

    def test_missing_review_goes_to_verifier(self):
        (self.dir / "out.txt").write_text("42\n")
        self.fb.cards["t_exe"]["status"] = "done"
        hflow.supervise(self.run_)
        self.assertEqual(self.fb.cards["t_fix1"]["assignee"], "flow-verifier")

    def test_real_pass_releases_summarizer(self):
        (self.dir / "REVIEW.md").write_text(REVIEWED)
        (self.dir / "out.txt").write_text("42\n")
        self.fb.hand_off("t_exe")
        hflow.supervise(self.run_)
        self.fb.cards["t_exe"]["status"] = "done"
        hflow.supervise(self.run_)
        self.assertTrue(self.run_["gate"]["released"])
        self.assertEqual(self.run_["gate"]["verdict"], "PASS")
        self.assertEqual(self.fb.cards["t_sum"]["status"], "ready")

    def test_gate_fail_at_cap_waits_for_user_then_unblock_allows_one_more(self):
        self.run_["gate"]["prior_rejections"] = 2
        (self.dir / "out.txt").write_text("41\n")
        self.fb.cards["t_exe"]["status"] = "done"
        hflow.supervise(self.run_)
        self.assertIn("evidence gate FAIL", self.run_["gate"]["stopped"])
        self.assertEqual(self.fb.created, 0)
        # cap reached on a live card, then the user unblocks it
        self.run_["gate"]["stopped"] = "x"
        self.fb.cards["t_exe"]["status"] = "ready"
        self.fb.cards["t_exe"]["events"].append("unblocked")
        hflow.supervise(self.run_)
        self.assertEqual((self.run_["gate"]["stopped"], self.run_["gate"]["extra"]), ("", 1))

    def test_stop_holds_even_while_review_is_unclaimed(self):
        for _ in range(2):                          # no progress, detected while the card waits in review
            self.fb.hand_off("t_exe")
            hflow.supervise(self.run_)
            if self.fb.cards["t_exe"]["status"] == "review" and not self.run_["gate"]["stopped"]:
                self.fb.send_back("t_exe")
        g = self.run_["gate"]
        self.assertTrue(g["stopped"] and g["stop_pending"])       # block refused in unclaimed review
        self.fb.cards["t_exe"]["status"] = "running"               # a verifier claims it…
        hflow.supervise(self.run_)
        self.assertEqual(self.fb.cards["t_exe"]["status"], "blocked")   # …and the retry blocks it
        self.assertFalse(g["stop_pending"])
        self.fb.cards["t_exe"]["status"] = "running"               # a late worker call moves it on again
        hflow.supervise(self.run_)
        self.assertEqual((self.fb.cards["t_exe"]["status"], g["extra"]), ("blocked", 0))
        self.assertNotIn("reclaim", [c[0] for c in self.fb.calls])


FAKE_CLAUDE = textwrap.dedent("""\
    #!/bin/bash
    # fake claude: behaviour from $FAKE_CLAUDE_MODE; writes out.txt in the workdir
    if [ "$1" = auth ]; then
      [ "$FAKE_CLAUDE_MODE" = nologin ] && echo '{"loggedIn": false}' || echo '{"loggedIn": true}'; exit 0
    fi
    case "$FAKE_CLAUDE_MODE" in
      good)  echo 42 > out.txt; echo '{"result":"done","session_id":"s1","is_error":false,"num_turns":3,"total_cost_usd":0.01}';;
      wrong) echo 41 > out.txt; echo '{"result":"all tests pass!","session_id":"s1","is_error":false,"num_turns":3}';;
      untested) echo 42 > out.txt; echo '{"result":"Built it, but the game is untested.","session_id":"s2","is_error":false}';;
      limit) echo '{"result":"Claude usage limit reached. Your limit will reset at 5pm","is_error":true}'; exit 1;;
      stream) echo '{"type":"system","subtype":"init","session_id":"s3","model":"sonnet"}'
              echo '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Write","input":{"file_path":"out.txt"}}]}}'
              echo 42 > out.txt
              echo '{"type":"result","subtype":"success","result":"done","session_id":"s3","is_error":false,"num_turns":2}';;
      slow)  echo '{"type":"system","subtype":"init","session_id":"s4","model":"sonnet"}'
             sleep 300 & wait; echo 42 > out.txt;;
    esac
    """)


class ClaudeRun(unittest.TestCase):
    def setUp(self):
        self.bin = Path(tempfile.mkdtemp(prefix="fake-claude-"))
        (self.bin / "claude").write_text(FAKE_CLAUDE)
        (self.bin / "claude").chmod(0o755)
        self.work = Path(tempfile.mkdtemp(prefix="claude-work-"))
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        HFLOW_CLAUDE_STATE=tempfile.mkdtemp(prefix="claude-state-"), HFLOW_NO_WATCH="1",
                        HFLOW_RUNS_DIR=tempfile.mkdtemp(prefix="flow-runs-"), CODE_REVIEWER="", CODE_FALLBACK="")
        self.env.pop("HFLOW_DRY_RUN", None)

    def call(self, mode, *extra, brief="do it"):
        proc = subprocess.run([sys.executable, str(SCRIPTS / "claude_run.py"), "--workdir", str(self.work),
                               "--model", "sonnet", *extra], input=brief, text=True, capture_output=True,
                              env=dict(self.env, FAKE_CLAUDE_MODE=mode))
        return proc.returncode, json.loads(proc.stdout)

    def test_pass_needs_evidence(self):
        code, out = self.call("good", "--check", "grep -qx 42 out.txt")
        self.assertEqual((code, out["verdict"]), (0, "PASS"))
        _, out = self.call("good", "--new")
        self.assertEqual(out["verdict"], "UNVERIFIED")

    def test_claude_saying_pass_is_not_enough(self):
        code, out = self.call("wrong", "--check", "grep -qx 42 out.txt")
        self.assertEqual((code, out["verdict"]), (1, "FAIL"))

    def test_no_progress_and_round_cap(self):
        self.call("wrong", "--check", "grep -qx 42 out.txt")
        _, out = self.call("wrong", "--resume", "s1")          # same check fails again
        self.assertEqual(out["verdict"], "STOP_NO_PROGRESS")
        self.call("wrong", "--resume", "s1")
        code, out = self.call("wrong", "--resume", "s1")       # 4th run refused
        self.assertEqual((code, out["verdict"]), (3, "STOP_ROUNDS"))

    def test_checks_stay_locked_on_resume(self):
        self.call("wrong", "--check", "grep -qx 42 out.txt")
        _, out = self.call("wrong", "--resume", "s1", "--check", "test -e out.txt")
        self.assertEqual(len(out["checks"]), 2)
        self.assertNotEqual(out["verdict"], "PASS")

    def test_stream_json_progress(self):
        code, out = self.call("stream", "--check", "grep -qx 42 out.txt")
        self.assertEqual((code, out["verdict"], out["session_id"]), (0, "PASS", "s3"))
        live = Path(out["live_log"]).read_text(encoding="utf-8")
        for bit in ("✓ Write out.txt", "✓ check", "verdict: PASS"):
            self.assertIn(bit, live)
        # the window's viewer (`--watch`) replays the same run in the same format and ends on the verdict
        view = subprocess.run([sys.executable, str(SCRIPTS / "claude_run.py"), "--watch",
                               str(Path(out["live_log"]).with_suffix(".jsonl"))],
                              capture_output=True, text=True, timeout=20)
        self.assertEqual(view.returncode, 0)
        for bit in ("Claude Code (sonnet)", "✓ Write out.txt", "verdict: PASS"):
            self.assertIn(bit, view.stdout)

    def test_sessions_show_and_resume_by_number(self):
        self.call("wrong", "--check", "grep -qx 42 out.txt", brief="# make out.txt say 42")
        env = dict(self.env)
        listing = subprocess.run([sys.executable, str(SCRIPTS / "claude_run.py"), "--sessions"],
                                 capture_output=True, text=True, env=env)
        self.assertEqual(listing.returncode, 0)
        self.assertIn(self.work.name, listing.stdout)            # one row per project folder
        self.assertIn("make out.txt say 42", listing.stdout)
        shown = subprocess.run([sys.executable, str(SCRIPTS / "claude_run.py"), "--show", "1"],
                               capture_output=True, text=True, env=env, timeout=20)
        self.assertIn("run 1", shown.stdout)
        self.assertIn("grep -qx 42 out.txt", shown.stdout)    # locked checks
        self.assertIn("verdict: FAIL", shown.stdout)          # the run's own recorded steps
        _, out = self.call("good", "--resume", "1")           # row 1 of --sessions → session s1
        self.assertEqual((out["session_id"], out["run"], out["verdict"]), ("s1", 2, "PASS"))

    def test_usage_limit(self):
        code, out = self.call("limit", "--check", "grep -qx 42 out.txt")
        self.assertEqual((code, out["verdict"]), (5, "LIMIT"))

    def test_guards(self):
        proc = subprocess.run([sys.executable, str(SCRIPTS / "claude_run.py"), "--workdir", str(Path.home()),
                               "--model", "sonnet"], input="x", text=True, capture_output=True, env=self.env)
        self.assertEqual(json.loads(proc.stdout)["verdict"], "ERROR")
        code, out = self.call("good", "--allow", "Bash(rm -rf *)")
        self.assertEqual(out["verdict"], "ERROR")
        code, out = self.call("good", "--check", "test_even_count_fixes_bug")   # a test name, not a command
        self.assertEqual(out["verdict"], "ERROR")
        self.assertIn("not a command", out["error"])

    def test_checks_that_cannot_fail_are_refused(self):
        for check in ("ls -R", "node --check game.js || true", "python3 -m http.server 8000", "test -d ."):
            code, out = self.call("good", "--check", check)
            self.assertEqual((code, out["verdict"]), (2, "ERROR"), check)
        self.assertFalse((self.work / "out.txt").exists())      # refused before Claude ran

    def test_defective_checks_are_refused_before_spending_quota(self):
        for name, check in DEFECTIVE.items():
            code, out = self.call("good", "--check", check)
            self.assertEqual((code, out["verdict"]), (2, "ERROR"), name)
        self.assertIn("always prints 0", self.call("good", "--check", DEFECTIVE["&& echo $?"])[1]["error"])
        self.assertFalse((self.work / "out.txt").exists())      # refused before Claude ran
        code, out = self.call("good", "--check", "grep -qx 42 out.txt")   # a sound check still runs
        self.assertEqual(out["verdict"], "PASS")

    def test_auto_resume_and_per_task_cap(self):
        self.call("good", "--check", "grep -qx 42 out.txt")
        _, out = self.call("good")                               # follow-up without --resume
        self.assertIn("resumed", out)
        self.assertEqual((out["run"], out["verdict"]), (2, "PASS"))   # locked check still runs
        for _ in range(3):                                      # 3 runs after a PASS are allowed
            _, out = self.call("good")
        self.assertEqual(out["verdict"], "PASS")

    def test_not_logged_in_and_untested(self):
        code, out = self.call("nologin", "--check", "grep -qx 42 out.txt")
        self.assertEqual((code, out["verdict"]), (6, "NOT_LOGGED_IN"))
        self.assertFalse((self.work / "out.txt").exists())
        code, out = self.call("untested", "--check", "grep -qx 42 out.txt")
        self.assertEqual(out["verdict"], "PASS")
        self.assertTrue(out.get("claude_untested"))



    def test_cancel_stops_a_run_without_counting_it(self):
        env = dict(self.env, FAKE_CLAUDE_MODE="slow")
        run = subprocess.Popen([sys.executable, str(SCRIPTS / "claude_run.py"), "--workdir", str(self.work),
                                "--model", "sonnet", "--check", "grep -qx 42 out.txt"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True, env=env)
        run.stdin.write("do it"); run.stdin.close()
        running = Path(self.env["HFLOW_CLAUDE_STATE"]) / "running"
        for _ in range(50):                                     # wait until claude is up
            if any("child" in p.read_text() for p in running.glob("*.json")):
                break
            time.sleep(0.1)
        cancel = subprocess.run([sys.executable, str(SCRIPTS / "claude_run.py"), "--cancel"],
                                capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(json.loads(cancel.stdout)["verdict"], "CANCELLED")
        out = json.loads(run.stdout.read())
        self.assertEqual((run.wait(timeout=30), out["verdict"]), (8, "CANCELLED"))
        self.assertFalse((self.work / "out.txt").exists())      # the sleeping fake never finished
        self.assertEqual(list(running.glob("*")), [])
        nothing = subprocess.run([sys.executable, str(SCRIPTS / "claude_run.py"), "--cancel"],
                                 capture_output=True, text=True, env=env)
        self.assertEqual(json.loads(nothing.stdout)["verdict"], "NOTHING_RUNNING")
        code, out = self.call("good", "--check", "grep -qx 42 out.txt")   # cap untouched: next run is run 1
        self.assertEqual((out["verdict"], out["run"]), ("PASS", 1))







class SithGuard(unittest.TestCase):
    """The sith-guard Hermes plugin's hooks, called the way Hermes calls them."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "sith_guard", SCRIPTS.parent / "plugins" / "sith-guard" / "__init__.py")
        self.g = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.g)

    def turn(self, msg, sid="s"):
        return self.g.on_pre_llm_call(session_id=sid, user_message=msg)

    def test_paths_point_at_this_repo(self):
        for name in ("HFLOW", "CODE_RUN", "JOBS", "VAULT"):
            self.assertTrue(Path(getattr(self.g, name)).expanduser().resolve().is_relative_to(SCRIPTS.resolve()),
                            f"{name} = {getattr(self.g, name)} is not in {SCRIPTS}")
        self.assertEqual(self.g.install_problem(), "")

    def test_moved_folder_is_reported_not_dispatched(self):
        self.g.HFLOW = "~/Downloads/Nowhere/scripts/hflow.py"
        ctx = self.turn("ใช้ local ให้ทีมทำ: เขียนสคริปต์นับคำ")["context"]
        self.assertIn("missing", ctx)
        self.assertIn("Do not run, dispatch", ctx)

    def test_claimed_dispatch_without_command_is_rewritten(self):
        self.turn("ใช้ local ให้ทีมทำ: เขียนสคริปต์นับคำ")
        out = self.g.on_transform_llm_output(response_text="รับทราบครับ ผมได้ส่งงานนี้ไปยังทีม Flow แล้วครับ",
                                             session_id="s")
        self.assertIn("ยังไม่ได้ส่งงานจริง", out)
        # next turn "ส่งเลย" carries the route forward
        self.assertIn("LOCAL", self.turn("ส่งเลย")["context"])

    def test_explanations_are_never_rewritten(self):
        self.turn("Mixture-of-Experts model คืออะไร อธิบายสั้นๆ")
        self.assertIsNone(self.g.on_transform_llm_output(
            response_text="MoE: router เลือก expert แล้ว token ถูกส่งไปยัง expert ไม่กี่ตัว", session_id="s"))
        self.turn("สร้างสคริปต์นับคำ")
        self.assertIsNone(self.g.on_transform_llm_output(
            response_text="ข้อมูลถูกส่งไปยังฟังก์ชัน count แล้วพิมพ์ผล", session_id="s"))

    def test_capability_list_is_not_a_dispatch_claim(self):
        intro = ("งานหลักที่ผมทำได้ครับ:\n💻 สร้าง/แก้โค้ด — ส่งทีมโค้ดทำ (Claude/local/API) พร้อมตรวจสอบอัตโนมัติ\n"
                 "📄 รายงาน — สรุปผลและจัดทำเอกสาร")
        for ask in ("ทำไรได้บ้าง", "สร้างเกมได้มั้ย", "what can you do?"):
            self.turn(ask)
            self.assertIsNone(self.g.on_transform_llm_output(response_text=intro, session_id="s"), ask)
        self.assertNotIn("context", self.turn("ขอบคุณครับ") or {})    # no phantom task carried over
        # even inside a real work turn, a description of the route is not a claim; saying it happened is
        self.turn("สร้างสคริปต์นับคำ")
        self.assertIsNone(self.g.on_transform_llm_output(
            response_text="งานแบบนี้ผมส่งทีมโค้ดทำได้ครับ เลือก (a) local หรือ (b) Claude", session_id="s"))
        for claim in ("ส่งงานให้ทีมแล้วครับ", "กำลังส่งงานให้ Claude ครับ", "dispatched to the team"):
            self.assertIn("ยังไม่ได้ส่งงานจริง", self.g.on_transform_llm_output(response_text=claim, session_id="s"))

    def test_success_claim_must_match_the_wrapper_verdict(self):
        self.turn("ใช้ Claude แก้บั๊กใน /x/median.py")
        self.g.on_post_tool_call(tool_name="terminal", session_id="s",
                                 args={"command": "~/Downloads/_Work/Sith/scripts/claude_run.py --workdir /x --model sonnet"},
                                 result='{"output": "{\\"verdict\\": \\"FAIL\\", \\"model\\": \\"sonnet\\"}"}')
        out = self.g.on_transform_llm_output(response_text="แก้ไขเสร็จสิ้นแล้วครับ ผ่านการตรวจสอบ", session_id="s")
        self.assertIn("verdict = FAIL", out)
        out = self.g.on_transform_llm_output(
            response_text="การแก้ไขได้ถูกดำเนินการไปแล้วครับ สถานะ DRY_RUN คือผ่านตามเกณฑ์", session_id="s")
        self.assertIn("verdict = FAIL", out)
        self.turn("ใช้ Claude แก้บั๊กใน /x/median.py")
        self.g.on_post_tool_call(tool_name="terminal", session_id="s",
                                 args={"command": "~/Downloads/_Work/Sith/scripts/claude_run.py --workdir /x --model sonnet"},
                                 result='{"output": "{\\"verdict\\": \\"PASS\\"}"}')
        self.assertIsNone(self.g.on_transform_llm_output(response_text="แก้ไขเสร็จแล้ว PASS 2/2", session_id="s"))

    def test_pass_keeps_claudes_untested_caveat(self):
        self.turn("ให้ Claude สร้างเกม Mario")
        self.g.on_post_tool_call(tool_name="terminal", session_id="s",
                                 args={"command": "~/Downloads/_Work/Sith/scripts/claude_run.py --workdir /x --model sonnet"},
                                 result='{"output": "{\\"verdict\\": \\"PASS\\", \\"claude_untested\\": true}"}')
        out = self.g.on_transform_llm_output(response_text="สร้างเกมเรียบร้อย PASS ✓", session_id="s")
        self.assertIn("ยังไม่ได้ทดสอบ", out)
        self.assertIsNone(self.g.on_transform_llm_output(
            response_text="PASS แต่ Claude บอกว่ายังไม่ได้ทดสอบเล่นจริง", session_id="s"))

    def test_grill_answers_never_trigger_a_dispatch(self):
        question = ("**ข้อ 2 — ใครทำ**\nให้ใครเป็นคนสร้าง\n1. Claude Code  ← แนะนำ\n2. ทีม local\n"
                    "— grill-me ข้อ 2 · ตอบเลขหรือพิมพ์เอง · \"พอแล้ว\" = สรุป")
        self.assertIn("grill-me", self.turn("/grill-me อยากทำเว็บร้านกาแฟ")["context"])
        # even if the first reply forgot the footer (and used (a)/(b)), the session stays a grill
        self.g.on_transform_llm_output(response_text="คำถามที่ 1\n(a) ร้านเดียว\n(b) หลายร้าน", session_id="s")
        self.assertIn("grill-me interview is running", self.turn("b")["context"])
        self.assertIsNone(self.g.on_transform_llm_output(response_text=question, session_id="s"))
        for start in ("grill me หน่อย อยากทำแอป", "ซักผมก่อนนะ"):
            self.assertIn("grill-me", self.turn(start, sid="t")["context"])
        for answer in ("b", "ให้ Claude Code ทำ", "ใช้ local"):
            ctx = self.turn(answer)["context"]
            self.assertIn("grill-me interview is running", ctx)
            self.assertNotIn("already chose", ctx)
            self.assertIsNone(self.g.on_pre_tool_call(tool_name="clarify", session_id="s"))
            self.g.on_transform_llm_output(response_text=question, session_id="s")
        # the summary has no footer: grilling is over and the route answer works again
        self.g.on_transform_llm_output(response_text="## สรุปการตัดสินใจ\nส่งเป็น brief ได้เลย (a) Local หรือ (b) Claude",
                                       session_id="s")
        self.assertIn("CLAUDE", self.turn("b")["context"])

    def test_model_switch_typed_mid_run(self):
        """23:10 Sith started Sonnet; 23:11 the user typed "เปลี่ยนเป็น Claude Opus" while it ran (out-of-band);
        Sith said it would stop and restart but ran nothing, and Sonnet kept going."""
        self.g.RUNNING_DIR = Path(tempfile.mkdtemp(prefix="running-"))
        marker = self.g.RUNNING_DIR / "1.json"
        marker.write_text(json.dumps({"pid": os.getpid(), "model": "sonnet", "workdir": "/x/ruin_work",
                                      "brief": "Greek ruin"}))
        self.turn("ให้ Claude แก้หน้าเว็บ Greek ตามรูป ref")
        self.assertIsNone(self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args={
            "command": "~/Downloads/_Work/Sith/scripts/claude_run.py --workdir /x --model sonnet"}))
        # the reply to the out-of-band message claims a restart without --cancel
        out = self.g.on_transform_llm_output(
            response_text="ผมจะทำการหยุดงานเดิมและเริ่มงานใหม่ด้วย Opus ให้ทันทีครับ", session_id="s")
        self.assertIn("ยังไม่ได้สั่งหยุดจริง", out)
        # next turn: the OOB message is only in the history
        history = [{"role": "user", "content": "ให้ Claude แก้หน้าเว็บ Greek"},
                   {"role": "user", "content": "[OUT-OF-BAND USER MESSAGE — x] เปลี่ยนเป็น Claude Opus "
                                               "[/OUT-OF-BAND USER MESSAGE]"}]
        ctx = self.g.on_pre_llm_call(session_id="s", user_message="ขอดูสถานะหน่อย",
                                     conversation_history=history)["context"]
        self.assertIn("--cancel", ctx)
        self.assertIn("--model opus", ctx)
        # the rerun is forced onto opus even if the model writes sonnet again
        fixed = self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args={
            "command": "~/Downloads/_Work/Sith/scripts/claude_run.py --workdir /x --model sonnet"})
        self.assertIn("--model opus", fixed["args"]["command"])
        self.assertIsNone(self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args={
            "command": "~/Downloads/_Work/Sith/scripts/claude_run.py --cancel"}))
        self.g.on_post_tool_call(tool_name="terminal", session_id="s",
                                 args={"command": "~/Downloads/_Work/Sith/scripts/claude_run.py --cancel"}, result="")
        self.assertIsNone(self.g.on_transform_llm_output(response_text="หยุดงาน Sonnet แล้ว เริ่มใหม่ด้วย Opus",
                                                         session_id="s"))
        marker.unlink()
        # questions that name two models set nothing
        self.assertEqual(self.g.named_model("opus กับ sonnet ต่างกันยังไง"), "")
        self.assertEqual(self.g.named_model("ใช้ haiku ก็พอ"), "haiku")

    def test_fail_continues_without_asking(self):
        self.g.RUNNING_DIR = Path(tempfile.mkdtemp(prefix="running-"))
        note = ('[IMPORTANT: Background process proc_1 exited (exit code 1). Command: ~/Downloads/_Work/Sith/scripts/'
                'claude_run.py --workdir /x --model opus ... {"verdict": "FAIL", "next": "Do not ask"}]')
        self.assertIn("do not ask the user", self.turn(note)["context"])
        self.assertIsNone(self.turn('[IMPORTANT: Background process proc_1 exited (exit code 0). Command: '
                                    '~/Downloads/_Work/Sith/scripts/claude_run.py ... {"verdict": "PASS"}]'))

    def test_background_dispatch_reports_back(self):
        cmd = "~/Downloads/_Work/Sith/scripts/claude_run.py --workdir /x --model opus --check 'test -s a'"
        out = self.g.on_pre_tool_call(tool_name="terminal", session_id="bg", args={"command": cmd, "background": True})
        self.assertTrue(out["args"]["notify_on_complete"])
        self.turn("ให้ Claude ทำงาน Greek ต่อ", sid="bg")
        self.g.on_post_tool_call(tool_name="terminal", session_id="bg", args={"command": cmd},
                                 result='{"output": "Background process started", "session_id": "proc_1"}')
        self.assertIsNone(self.g.on_transform_llm_output(
            response_text="เริ่มงานด้วย Opus เรียบร้อยครับ กำลังทำงานอยู่เบื้องหลัง", session_id="bg"))

    def test_dry_run_cannot_be_bypassed(self):
        out = self.g.on_pre_tool_call(tool_name="terminal", session_id="d", args={
            "command": "export HFLOW_DRY_RUN=0 && ~/Downloads/_Work/Sith/scripts/claude_run.py --workdir /x --model sonnet"})
        self.assertEqual(out["action"], "block")

    def test_ampersand_in_brief_is_not_backgrounding(self):
        cmd = ("~/Downloads/_Work/Sith/scripts/claude_run.py --workdir /x --model opus --check \"test -s a && test -s b\""
               " <<'BRIEF'\nFix Materials & Architecture && more\nBRIEF")
        out = self.g.on_pre_tool_call(tool_name="terminal", session_id="amp", args={"command": cmd})["args"]["command"]
        self.assertIn("test -s a && test -s b", out)                  # the check is left alone
        self.assertIn("Fix Materials and Architecture and more", out)
        self.assertNotIn("&", out.split("<<", 1)[1])


    def test_reply_header_names_the_models(self):
        import types                     # stand-in for hermes_cli.skin_engine (Hermes needs a newer Python)
        skin = types.SimpleNamespace(branding={"response_label": " ✦ Sith "})
        skin.get_branding = lambda key, fallback="": skin.branding.get(key, fallback)
        engine = types.ModuleType("hermes_cli.skin_engine")
        engine.get_active_skin = lambda: skin
        self.addCleanup(lambda: [sys.modules.pop(m, None) for m in ("hermes_cli", "hermes_cli.skin_engine")])
        sys.modules.update({"hermes_cli": types.ModuleType("hermes_cli"), "hermes_cli.skin_engine": engine})
        get_active_skin = engine.get_active_skin
        self.g.on_pre_llm_call(session_id="h", user_message="สวัสดี", model="Gemma4")
        self.assertIn("(Gemma4)", get_active_skin().get_branding("response_label"))
        self.g.on_pre_llm_call(session_id="h", user_message="ให้ Claude สร้างเกม", model="Gemma4")
        self.g.on_post_tool_call(tool_name="terminal", session_id="h",
                                 args={"command": "~/Downloads/_Work/Sith/scripts/claude_run.py --workdir /x --model opus"},
                                 result='{"output": "{\\"model\\": \\"opus\\", \\"verdict\\": \\"PASS\\", '
                                        '\\"model_id\\": \\"claude-opus-5-5\\"}"}')
        label = get_active_skin().get_branding("response_label")
        self.assertIn("(Gemma4 · งาน: Claude Opus 5.5)", label)
        self.assertEqual(label.count("("), 1)                     # never stacks turn after turn
        self.g.on_pre_llm_call(session_id="h", user_message="ขอบคุณ", model="Gemma4")
        self.assertNotIn("Claude", get_active_skin().get_branding("response_label"))

    def test_looking_at_sessions_is_not_a_dispatch(self):
        self.turn("Claude ทำถึงไหนแล้ว มี session ไหนบ้าง")
        for cmd in ("~/Downloads/_Work/Sith/scripts/claude_run.py --sessions",
                    "~/Downloads/_Work/Sith/scripts/claude_run.py --show 1"):
            self.g.on_post_tool_call(tool_name="terminal", session_id="s", args={"command": cmd},
                                     result='{"output": "run 1 sonnet FAIL"}')
        st = self.g._st("s")
        self.assertFalse(st.get("dispatched"))
        self.assertFalse(st.get("verdict"))       # an old run's FAIL must not rewrite this turn's answer

    def test_dispatch_detection_respects_executable_and_segment(self):
        for flag in ("--help", "-h", "--playbooks", "--sessions", "--projects", "--show", "--watch",
                     "--engines", "--diff", "--undo", "--cancel"):
            for cmd in (f'{self.g.CODE_RUN} {flag}', f'echo hi; {self.g.CODE_RUN} {flag} 2>&1',
                        f'env FOO=1 python3 {self.g.CODE_RUN} {flag} && echo done'):
                with self.subTest(cmd=cmd):
                    self.turn("fix bug")
                    self.g.on_post_tool_call(tool_name="terminal", session_id="s", args={"command": cmd},
                                             result='{"verdict": "FAIL"}')
                    self.assertFalse(self.g._st("s")["dispatched"])
                    self.assertIsNone(self.g.on_transform_llm_output(response_text="เรียบร้อยแล้วครับ", session_id="s"))
        for cmd in ('echo code_run.py', 'grep code_run.py README.md', 'cat code_run.py',
                    'git diff -- code_run.py', 'echo "hi; code_run.py --model local"',
                    'echo hflow.py --pipeline', "cat <<'EOF'\ncode_run.py --model local\nEOF"):
            with self.subTest(cmd=cmd):
                self.turn("fix bug")
                self.g.on_post_tool_call(tool_name="terminal", session_id="s", args={"command": cmd}, result="ok")
                self.assertFalse(self.g._st("s")["dispatched"])
        for sep in ('; ', ' && ', ' || ', ' | ', '\n', ' & '):
            cmd = f'{self.g.CODE_RUN} --workdir /tmp/x --model local{sep}echo --sessions'
            with self.subTest(cmd=cmd):
                self.turn("fix bug")
                self.g.on_post_tool_call(tool_name="terminal", session_id="s", args={"command": cmd}, result="not json")
                self.assertTrue(self.g._st("s")["dispatched"])
                self.assertIn("NO_VERDICT", self.g.on_transform_llm_output(response_text="เสร็จแล้วครับ", session_id="s"))
        for cmd in ('env FOO=1 python3 code_run.py --model local',
                    'code_run.py --model local; code_run.py --sessions',
                    'echo "escaped \\"; not a command"; code_run.py --model local',
                    'echo vault.py; code_run.py --model local'):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.g.is_dispatch_cmd(cmd))
        for cmd, expected in (('env FOO=1 python3 hflow.py --pipeline x', True),
                              ('hflow.py; echo --pipeline', False),
                              ('grep "hflow.py --pipeline" README.md', False)):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.g.is_dispatch_cmd(cmd), expected)

    def test_blocked_terminal_is_not_dispatched(self):
        for result, kw in (("ok", {"status": "blocked"}), ("[sith-guard] blocked", {}),
                           ({"error": "[sith-guard] Only read-only shell commands"}, {})):
            with self.subTest(result=result, kw=kw):
                self.turn("fix bug")
                self.g.on_post_tool_call(tool_name="terminal", session_id="s",
                    args={"command": f'{self.g.CODE_RUN} --model local'}, result=result, **kw)
                self.assertFalse(self.g._st("s")["dispatched"])
                self.assertIsNone(self.g.on_transform_llm_output(response_text="เรียบร้อย", session_id="s"))

    def test_background_result_shapes_keep_running_verdict(self):
        for result, args, kw in (("Background process started", {}, {}),
                ({"yielded_to_background": True}, {}, {}),
                ({"promoted_from_foreground": "timeout reached"}, {}, {}),
                ('{"promoted_from_foreground": "timeout reached"}', {}, {}),
                ("ok", {}, {"promoted_from_foreground": True}),
                ("ok", {"background": True}, {}),
                ({"verdict": "FAIL"}, {}, {}), ({"verdict": "FAIL"}, {"background": True}, {}),
                ({"output": "[sith-guard] inspection completed", "verdict": "FAIL"}, {}, {})):
            with self.subTest(result=result, args=args, kw=kw):
                self.turn("fix bug")
                self.g.on_post_tool_call(tool_name="terminal", session_id="s",
                    args={"command": f'{self.g.CODE_RUN} --model local', **args}, result=result, **kw)
                self.assertTrue(self.g._st("s")["dispatched"])
                self.assertEqual(self.g._st("s")["verdict"], "FAIL" if isinstance(result, dict) and "verdict" in result else "")

    def test_pstack_dispatch_preserves_pre_hook_changes(self):
        self.turn("ใช้ opus แก้บั๊ก")
        cmd = (f'{self.g.CODE_RUN} --model sonnet --playbook bug-fix --runtime-check "echo a; echo b"; '
               "echo --sessions <<'BRIEF'\nFix A & B\nBRIEF")
        out = self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args={"command": cmd, "background": True})
        self.assertTrue(out["args"]["notify_on_complete"])
        self.assertIn("--model opus", out["args"]["command"])
        self.assertIn("Fix A and B", out["args"]["command"])
        self.g.on_post_tool_call(tool_name="terminal", session_id="s", args=out["args"], result='{"verdict":"FAIL"}')
        self.assertIn("verdict = FAIL", self.g.on_transform_llm_output(response_text="เสร็จแล้ว", session_id="s"))

    def test_dispatch_ignores_quoted_heredoc_markers_and_hflow_help(self):
        for cmd, expected in (("echo '<<'; code_run.py --model local", True),
                              ("hflow.py --pipeline --help", False),
                              ("hflow.py --pipeline; echo --help", True),
                              ("cat <<'EOF'; code_run.py --model local\nbrief\nEOF", True),
                              ("cat <<'EOF'\nbrief\nEOF\nclaude_run.py --model opus", True)):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.g.is_dispatch_cmd(cmd), expected)

    def test_terminal_post_hook_uses_result_status_and_metadata(self):
        cmd = f"{self.g.CODE_RUN} --model local"
        for result, status, dispatched, verdict in (
                ({"status": "blocked", "output": ""}, "", False, ""),
                ("[sith-guard] Do not call this command", "", False, ""),
                ({"status": "yielded_to_background", "output": ""}, "", True, ""),
                ("ok", "yielded_to_background", True, ""),
                ({"output": "ok", "promoted_from_foreground": False}, "", True, "NO_VERDICT")):
            with self.subTest(result=result, status=status):
                self.turn("fix bug")
                self.g.on_post_tool_call(tool_name="terminal", args={"command": cmd}, result=result,
                                         session_id="s", status=status)
                self.assertEqual(self.g._st("s")["dispatched"], dispatched)
                self.assertEqual(self.g._st("s")["verdict"], verdict)

    def test_asking_for_sessions_runs_the_list(self):
        ctx = self.turn("เปิดดู session ที่มีหน่อย")["context"]
        self.assertIn("code_run.py --sessions --open", ctx)
        ctx = self.turn("มี session ไหนบ้าง")["context"]
        self.assertIn("--sessions`", ctx)
        self.assertNotIn("--open", ctx)
        self.assertIn("CLAUDE", self.turn("ใช้ Claude แก้บั๊กใน /x/median.py")["context"])   # work still routes

    def test_asking_for_jobs_runs_the_jobs_view(self):
        self.assertIn("jobs.py`", self.turn("ดู current jobs")["context"])
        self.assertIn("jobs.py --open", self.turn("เปิดดู jobs หน่อย")["context"])
        self.assertIn("jobs.py", self.turn("มีงานค้างไหม")["context"])
        self.assertIsNone(self.turn("สร้าง cron job เตือนทุกเช้า 8 โมง"))      # new work, not a look

    def test_real_dispatch_is_left_alone(self):
        self.turn("ใช้ local ให้ทีมทำ: เขียนสคริปต์นับคำ")
        self.g.on_post_tool_call(tool_name="terminal", session_id="s",
                                 args={"command": "python3 ~/Downloads/_Work/Sith/scripts/hflow.py --pipeline --wait"})
        self.assertIsNone(self.g.on_transform_llm_output(response_text="ส่งงานให้ทีมแล้วครับ", session_id="s"))

    def test_routing_question_is_not_a_claim(self):
        self.turn("สร้างเกม snake")
        self.assertIsNone(self.g.on_transform_llm_output(
            response_text="งานนี้จะให้ใช้โมเดลไหนครับ (a) Local ... (b) Claude ... ส่งให้ทีม", session_id="s"))

    def test_choice_injects_next_step_and_blocks_clarify(self):
        ctx = self.turn("ใช้ Claude แก้บั๊กใน /x/median.py")["context"]
        self.assertIn("code_run.py", ctx)
        self.assertIn("--playbook", ctx)
        self.assertIn("--runtime-check", ctx)
        self.assertEqual(self.g.on_pre_tool_call(tool_name="clarify", args={}, session_id="s")["action"], "block")
        self.assertIsNone(self.turn("Mixture-of-Experts คืออะไร"))

    def test_routes_local_api_and_team(self):
        ctx = self.turn("ใช้ local เขียนสคริปต์นับคำในไฟล์")["context"]
        self.assertIn("--model local", ctx)
        ctx = self.turn("ใช้ local ให้ทีมทำรายงานเปรียบเทียบ framework")["context"]
        self.assertIn("sith_flow discovery and planning", ctx)
        self.assertIn("native clarify", ctx)
        ctx = self.turn("(c)")["context"]
        self.assertIn("--model api", ctx)

    def test_claude_model_pick_does_not_hijack_other_engines(self):
        self.turn("เปลี่ยนเป็น opus")
        run = "~/Downloads/_Work/Sith/scripts/code_run.py --workdir /x --model {} --check 'test -s a' <<'BRIEF'\nx\nBRIEF"
        out = self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args={"command": run.format("sonnet")})
        self.assertIn("--model opus", out["args"]["command"])
        out = self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args={"command": run.format("local")})
        self.assertTrue(out is None or "--model local" in out["args"]["command"])
        model = "'antigravity:Fixture Model (High)'"
        out = self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args={"command": run.format(model)})
        self.assertTrue(out is None or f"--model {model}" in out["args"]["command"])

    def test_undo_only_when_asked(self):
        self.turn("สร้างเว็บต่อ")
        cmd = {"command": "~/Downloads/_Work/Sith/scripts/code_run.py --undo myproj"}
        self.assertEqual(self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args=cmd)["action"], "block")
        self.assertIn("--undo", self.turn("ย้อนกลับที่แก้เมื่อกี้หน่อย")["context"])
        self.assertIsNone(self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args=cmd))
        self.assertIn("--engines", self.turn("ตอนนี้โมเดลไหนใช้ได้บ้าง")["context"])

    def test_pentest_routes_to_aunda_with_authorization_gate(self):
        ctx = self.turn("ช่วย pentest หาช่องโหว่เว็บไซต์หน่อย")["context"]
        self.assertIn("Aunda", ctx)
        self.assertIn("AUTHORIZED", ctx)
        self.assertIn("not code_run", ctx)
        self.assertIn("aunda", self.turn("ใช้ nmap สแกน staging ของผม 10.0.0.5")["context"].lower())
        # a defensive code fix that merely mentions a vuln class stays on the coding route (not Aunda)
        self.assertIn("code_run.py", self.turn("ใช้ Claude แก้บั๊ก XSS ใน repo ฉัน src/app.js")["context"])

    def test_interpreter_prefix_is_removed(self):
        self.turn("x")
        out = self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args={
            "command": "python3 ~/Downloads/_Work/Sith/scripts/hflow.py --pipeline --wait --prompt-file - <<'BRIEF'\nx\nBRIEF",
            "background": True})
        self.assertEqual(out["action"], "modify")
        self.assertTrue(out["args"]["command"].startswith("~/Downloads/_Work/Sith/scripts/hflow.py --pipeline"))
        self.assertTrue(out["args"]["background"])

    def test_clarify_once_per_turn_and_no_raw_claude(self):
        self.turn("สร้างเกม snake")
        self.assertIsNone(self.g.on_pre_tool_call(tool_name="clarify", args={}, session_id="s"))
        self.assertEqual(self.g.on_pre_tool_call(tool_name="clarify", args={}, session_id="s")["action"], "block")
        block = self.g.on_pre_tool_call(tool_name="terminal", session_id="s",
                                        args={"command": "cd /x && claude -p 'fix' --model opus"})
        self.assertEqual(block["action"], "block")

    def test_direct_antigravity_block_leaves_pending_approval_in_place(self):
        pending = {"call_id": "existing-approval"}
        self.g._st("s")["wifi_scan_menu"] = pending
        for command in ("agy", "agy --print 'fixture'", "cd /tmp && env TERM=dumb /opt/homebrew/bin/agy models"):
            with self.subTest(command=command):
                args = {"command": command}
                block = self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args=args)
                self.assertEqual(block["action"], "block")
                self.g.on_post_tool_call(tool_name="terminal", session_id="s", args=args,
                                         result=block["message"], status="blocked")
                self.assertIs(self.g._st("s")["wifi_scan_menu"], pending)

    def test_antigravity_login_result_does_not_claim_dispatch_succeeded(self):
        args = {"command": f"{self.g.CODE_RUN} --workdir /tmp --model 'antigravity:Fixture Model'"}
        report = {"verdict": "NOT_LOGGED_IN", "engine": "antigravity:Fixture Model"}
        self.g.on_post_tool_call(tool_name="terminal", args=args, session_id="s",
                                 result=json.dumps({"output": json.dumps(report)}))
        out = self.g.on_transform_llm_output(response_text="The work is done.", session_id="s")
        self.assertIn("`agy`", out)
        self.assertNotIn("`claude /login`", out)

    def test_antigravity_doctor_is_inspection(self):
        args = {"command": f"{self.g.CODE_RUN} --antigravity-probe=doctor --model antigravity:fixture",
                "background": True}
        self.assertFalse(self.g.is_dispatch_cmd(args["command"]))
        self.assertIsNone(self.g.on_pre_tool_call(tool_name="terminal", session_id="s", args=args))
        self.g.on_post_tool_call(tool_name="terminal", args=args, session_id="s", result='{"verdict":"BLOCKED"}')
        self.assertFalse(self.g._st("s")["dispatched"])

    def vault_setup(self, approval="auto"):
        """A copy of the fixture vault; vault.py (here and inside the guard) points at it."""
        tmp = Path(tempfile.mkdtemp()).resolve()       # /var → /private/var: the guard matches resolved paths
        shutil.copytree(SCRIPTS.parent / "evals" / "fixtures" / "vault", tmp / "vault")
        for k, v in {"OBSIDIAN_VAULT_PATH": str(tmp / "vault"), "VAULT_STATE": str(tmp / "state"),
                     "VAULT_APPROVAL": approval, "VAULT_PRIVATE": "Private"}.items():
            self.addCleanup(os.environ.pop, k, None) if k not in os.environ else None
            os.environ[k] = v
        (tmp / "vault" / "Private").mkdir()
        (tmp / "vault" / "Private" / "diary.md").write_text("secret")
        return tmp / "vault"

    def vault_cmd(self, *args, stdin=""):
        """Run vault.py the way Sith does, passing its output through the guard's post hook."""
        import shlex
        cmd = "~/Downloads/_Work/Sith/scripts/vault.py " + " ".join(map(shlex.quote, args))
        block = self.g.on_pre_tool_call(tool_name="terminal", args={"command": cmd}, session_id="s")
        if block and block.get("action") == "block":
            return block["message"]
        out = subprocess.run([str(SCRIPTS / "vault.py"), *args], input=stdin, capture_output=True, text=True)
        text = out.stdout + out.stderr
        self.g.on_post_tool_call(tool_name="terminal", args={"command": cmd}, session_id="s",
                                 result=json.dumps({"output": text}))
        return text

    def proposed_id(self, out):
        return re.search(r"vault proposal (v-[0-9a-f]{6})", out).group(1)

    def test_vault_adding_a_note_the_user_asked_for_needs_no_second_turn(self):
        vault = self.vault_setup()
        self.turn("จดลง Obsidian หน่อยว่า Godot export เป็น Android ได้ ต้องติดตั้ง Android SDK ก่อน")
        out = self.vault_cmd("propose", "append", "--note", "Godot Notes", stdin="export Android ได้\n")
        self.assertIn("run `vault.py apply", out)
        self.assertIn("APPLIED", self.vault_cmd("apply", self.proposed_id(out)))
        self.assertIn("Android", (vault / "Godot Notes.md").read_text())
        self.assertIsNone(self.g.on_transform_llm_output(response_text="บันทึกลง Obsidian แล้วครับ", session_id="s"))
        # a question about the notes is not a request to write: the same append waits for อนุมัติ
        self.turn("ในโน้ต Obsidian ของผม Godot ใช้ภาษาอะไรนะ")
        out = self.vault_cmd("propose", "append", "--note", "Godot Notes", stdin="GDScript\n")
        self.assertIn("not approved", self.vault_cmd("apply", self.proposed_id(out)))

    def test_vault_edits_and_deletes_still_wait_for_approval(self):
        self.vault_setup()
        self.turn("แก้โน้ต Godot Notes ใน Obsidian ให้บอกว่า export เป็น Web ได้")
        out = self.vault_cmd("propose", "edit", "--note", "Godot Notes", "--find", "export เป็น HTML5 ได้",
                             stdin="export เป็น Web ได้")
        pid = self.proposed_id(out)
        self.assertIn("ask: อนุมัติ", out)
        self.assertIn("not approved", self.vault_cmd("apply", pid))
        history = [{"role": "assistant", "content": f"```diff …```\nอนุมัติ {pid} ไหมครับ"}]
        self.g.on_pre_llm_call(session_id="s", user_message="อนุมัติ", conversation_history=history)
        self.assertIn("APPLIED", self.vault_cmd("apply", pid))

    def test_vault_approval_always_keeps_the_old_two_turns(self):
        self.vault_setup(approval="always")
        self.turn("สร้างโน้ตใหม่ใน Obsidian ชื่อ Android Export")
        out = self.vault_cmd("propose", "create", "--note", "Android Export", stdin="SDK ก่อน\n")
        self.assertIn("not approved", self.vault_cmd("apply", self.proposed_id(out)))

    def test_generic_save_claim_on_non_vault_turn_is_preserved(self):
        for user, command, reply in (
                ("check status", "", "บันทึก config.toml แล้วครับ"),
                ("update config.toml", "grep vault.py README.md", "บันทึก config.toml แล้วครับ"),
                ("update config.toml", "vault.py --help", "บันทึก config.toml แล้วครับ ส่วน Obsidian เปิดดูได้ครับ"),
                ("ดู current jobs", "", "บันทึกความจำแล้วครับ"),
                ("check status", "", "I haven't saved anything to Obsidian.")):
            with self.subTest(user=user, command=command, reply=reply):
                self.turn(user)
                if command:
                    self.g.on_post_tool_call(tool_name="terminal", session_id="s",
                                             args={"command": command}, result="usage: vault.py")
                self.assertIsNone(self.g.on_transform_llm_output(response_text=reply, session_id="s"))

    def test_unapplied_vault_save_claim_is_replaced(self):
        for user, reply in (("บันทึกลง Obsidian ให้หน่อย", "บันทึกเรียบร้อยครับ"),
                            ("check status", "บันทึกลง Obsidian แล้วครับ"),
                            ("check status", "บันทึกไว้ในโน้ตเรียบร้อยแล้วครับ"),
                            ("check status", "Saved the summary to the vault.")):
            with self.subTest(user=user, reply=reply):
                self.turn(user)
                out = self.g.on_transform_llm_output(response_text=reply, session_id="s")
                self.assertIn("รอบนี้ไม่มีการ apply", out or "")

    def test_unapplied_vault_proposal_is_shown_on_a_turn_without_vault_keywords(self):
        self.vault_setup(approval="always")
        self.turn("ขอเพิ่มเรื่อง Android SDK")
        proposal = self.vault_cmd("propose", "append", "--note", "Godot Notes", stdin="SDK ก่อน\n")
        pid = self.proposed_id(proposal)
        for reply, expected in (("เพิ่มแล้วครับ", "รอบนี้ไม่มีการ apply"),
                                ("รออนุมัติครับ", "รออนุมัติ (ยังไม่ได้เขียนลง vault)")):
            with self.subTest(reply=reply):
                out = self.g.on_transform_llm_output(response_text=reply, session_id="s")
                self.assertIn(expected, out or "")
                self.assertIn(pid, out)

    def test_pending_vault_proposal_does_not_turn_config_update_into_vault_save(self):
        self.vault_setup(approval="always")
        self.turn("จดลง Obsidian ว่าต้องลง Android SDK")
        proposal = self.vault_cmd("propose", "append", "--note", "Godot Notes", stdin="SDK ก่อน\n")
        history = [{"role": "assistant", "content": proposal}]
        self.g.on_pre_llm_call(session_id="s", user_message="update config.toml", conversation_history=history)
        self.assertIsNone(self.g.on_transform_llm_output(response_text="บันทึก config.toml แล้วครับ", session_id="s"))

    def test_vault_read_only_shell_is_allowed(self):
        vault = self.vault_setup()
        self.turn("ไฟล์ใน Obsidian มีอะไรบ้าง")
        look = lambda cmd: self.g.on_pre_tool_call(tool_name="terminal", args={"command": cmd}, session_id="s")
        self.assertIsNone(look(f'ls -la "{vault}"'))
        self.assertIsNone(look(f'cd ~/Downloads/_Work/Sith/scripts && ./vault.py pending && ls "{vault}"'))
        self.assertIsNone(look(f'grep -rn Godot "{vault}" | head -5'))
        for cmd in (f'rm "{vault}/Ideas.md"', f'echo x > "{vault}/Ideas.md"', f'cat "{vault}/Private/diary.md"',
                    f'find "{vault}" -name "*.md" -delete', f'ls "{vault}/.obsidian"'):
            self.assertEqual(look(cmd)["action"], "block", cmd)

    def test_compound_vault_checks_each_target_and_blocks_indirection(self):
        vault = self.vault_setup()
        for cmd in (f'hermes usage --help; ls -la "{vault}"',
                    f'echo "unrelated; rm elsewhere"; ls "{vault}"',
                    'hermes usage --help; ls -la ~/Downloads/_Work/Sith/runs/vault'):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.g.vault_read_only(cmd), "")
                self.assertIsNone(self.g.on_pre_tool_call(tool_name="terminal", args={"command": cmd}))
        for cmd in (f'hermes usage --help; rm -rf "{vault}"', f'V="{vault}"; rm $V',
                    f'cat "{vault}/Ideas.md" > /tmp/out', f'cat "{vault}" | xargs rm',
                    f'eval ls "{vault}"', f'sh -c \'ls "{vault}"\'', f'ls $(echo "{vault}")',
                    f'ls `echo "{vault}"`', f'(ls "{vault}")', f'sed -n p "{vault}/Ideas.md"',
                    f'tee "{vault}/Ideas.md"', f'find "{vault}" -exec echo {{}} \\;',
                    f'find "{vault}" -ok rm {{}} \\;', f'find "{vault}" -delete',
                    f'hermes usage --help; cat "{vault}/Private/diary.md"',
                    f'hermes usage --help; ls "{vault}/.obsidian"', f'cd "{vault}"; rm Ideas.md',
                    f'cd "{vault}"; cat Private/diary.md', f'cd "{vault}"; ls .obsidian',
                    f'grep --file={vault}/Private/diary.md README.md',
                    f'cat "{vault}/Ideas.md" <<\'EOF\'\nhello\nEOF'):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.g.vault_read_only(cmd))
                self.assertEqual(self.g.on_pre_tool_call(tool_name="terminal", args={"command": cmd})["action"], "block")

    def test_vault_shell_blocks_writes_in_connected_segments(self):
        vault = self.vault_setup()
        for cmd in (f'ls "{vault}" | tee output.txt', f'ls "{vault}" | cat > output.txt',
                    f'cat <<EOF; touch "{vault}/x"\nhello\nEOF',
                    f'cat <<EOF\nhello\nEOF\ntouch "{vault}/x"', f'echo "<<"; touch "{vault}/x"',
                    'touch "$OBSIDIAN_VAULT_PATH/Ideas.md"', 'touch "runs/"vault/x',
                    f'find "{vault}" -execdir echo {{}} \\;',
                    f'cd "{vault}"; grep --file=Private/diary.md Ideas.md'):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.g.vault_read_only(cmd))
                out = self.g.on_pre_tool_call(tool_name="terminal", args={"command": cmd})
                self.assertEqual((out or {}).get("action"), "block")
        self.assertEqual(self.g.vault_read_only(f'echo x > output.txt; ls "{vault}" | head -5'), "")

    def test_vault_shell_checks_terminal_workdir(self):
        vault = self.vault_setup()
        for cmd, workdir in (("touch Ideas.md", vault), ("cat Private/diary.md", vault),
                             ("ls", vault / "Private")):
            with self.subTest(cmd=cmd, workdir=workdir):
                out = self.g.on_pre_tool_call(tool_name="terminal",
                                              args={"command": cmd, "workdir": str(workdir)})
                self.assertEqual((out or {}).get("action"), "block")
        self.assertIsNone(self.g.on_pre_tool_call(tool_name="terminal",
                                                 args={"command": "ls", "workdir": str(vault)}))

    # ---- computer use
    def cu(self, **args):
        return self.g.on_pre_tool_call(tool_name="computer_use", args=args, session_id="s")

    def see(self, app, *elements, action="capture", result=None):
        """A capture of `app` with elements (role, label) numbered from 1, as computer_use returns it."""
        payload = result or json.dumps({"mode": "som", "app": app, "window_title": "w", "elements": [
            {"index": i, "role": r, "label": l, "bounds": [10 * i, 10, 8, 8], "app": app}
            for i, (r, l) in enumerate(elements, 1)]})
        self.g.on_post_tool_call(tool_name="computer_use", args={"action": action}, result=payload, session_id="s")

    def cu_setup(self):
        import tempfile
        self.g.DESKTOP_LOG = Path(tempfile.mkdtemp())
        self.g.cu_bypass = lambda sid: False
        self.turn("เปิด Notes แล้วพิมพ์ shopping list ให้หน่อย")

    def test_computer_use_looks_before_acting_and_by_tier(self):
        self.cu_setup()
        self.assertIsNone(self.cu(action="capture", mode="som"))
        self.assertIn("Capture first", self.cu(action="click", element=1)["message"])
        self.see("Notes", ("AXTextArea", "body"), ("AXButton", "New Note"))
        self.assertIsNone(self.cu(action="click", element=2))
        self.assertIsNone(self.cu(action="type", text="milk, eggs"))
        self.see("Google Chrome", ("AXLink", "Docs"))
        self.assertIn("`browser` tool", self.cu(action="click", element=1)["message"])
        self.assertIsNone(self.cu(action="scroll", direction="down"))
        self.see("Terminal", ("AXTextArea", "shell"))
        self.assertIsNone(self.cu(action="click", element=1))
        self.assertIn("`terminal` tool", self.cu(action="type", text="rm -rf build")["message"])
        self.see("System Settings", ("AXCheckBox", "FileVault"))
        self.assertIn("look-only", self.cu(action="click", element=1)["message"])
        self.assertIn("look-only", self.cu(action="focus_app", app="1Password 8")["message"])
        log = (self.g.DESKTOP_LOG / next(self.g.DESKTOP_LOG.iterdir()).name).read_text()
        self.assertIn('"blocked"', log)
        self.assertNotIn("rm -rf build", log)        # typed text is redacted in the audit log
        self.g.cu_bypass = lambda sid: True
        self.see("Notes", ("AXButton", "New Note"))
        self.assertIn("--yolo", self.cu(action="click", element=1)["message"])

    def test_computer_use_never_types_secrets_or_into_password_fields(self):
        self.cu_setup()
        self.see("Mail", ("AXSecureTextField", "Password"), ("AXTextArea", "body"))
        self.assertIsNone(self.cu(action="click", element=1))
        self.assertIn("password", self.cu(action="type", text="hunter2")["message"])
        self.assertIsNone(self.cu(action="click", element=2))
        self.assertIn("API key", self.cu(action="type", text="key: sk-ant-api03-abcdefghijklmnopqrstu")["message"])
        self.assertIn("card number", self.cu(action="type", text="4111 1111 1111 1111")["message"])
        self.assertIn("ID number", self.cu(action="type", text="1103700012345")["message"])
        self.assertIsNone(self.cu(action="type", text="ประชุมวันที่ 12/11/2026 เวลา 10:00"))

    def test_computer_use_send_waits_for_the_users_approval(self):
        self.cu_setup()
        self.see("Mail", ("AXButton", "Send"), ("AXButton", "Bold"))
        self.assertIsNone(self.cu(action="click", element=2))
        block = self.cu(action="click", element=1)
        self.assertIn("approval", block["message"])
        self.assertTrue(self.g.CU_IRREVERSIBLE.search("ส่งอีเมล"))
        self.assertIn("approval", self.cu(action="click", coordinate=[14, 14])["message"])   # same button by pixel
        self.assertIn("approval", self.cu(action="key", keys="cmd+return")["message"])
        out = self.g.on_transform_llm_output(response_text="เขียนอีเมลไว้ให้แล้วครับ รอคุณดูก่อน", session_id="s")
        self.assertIn("รออนุมัติ", out)
        self.assertIn("APPROVED", self.turn("อนุมัติ")["context"])
        self.assertIsNone(self.cu(action="click", element=1))
        self.turn("เขียนอีกฉบับ")                          # approval is for that one turn only
        self.assertIn("approval", self.cu(action="click", element=1)["message"])
        self.assertIn("NOT approve", self.turn("ไม่อนุมัติ ยังไม่ต้องส่ง")["context"])

    def test_computer_use_claims_must_match_what_ran(self):
        self.cu_setup()
        self.cu(action="click", element=1)                 # blocked: nothing captured yet
        out = self.g.on_transform_llm_output(response_text="กดปุ่มให้เรียบร้อยแล้วครับ", session_id="s")
        self.assertIn("ยังไม่ได้ทำอะไรบนเครื่องจริง", out)
        self.see("Notes", ("AXButton", "New Note"))
        self.assertIsNone(self.cu(action="click", element=1))
        self.see("Notes", action="click", result=json.dumps({"ok": True, "action": "click", "verdict": "done"}))
        out = self.g.on_transform_llm_output(response_text="สร้างโน้ตใหม่เรียบร้อยแล้วครับ", session_id="s")
        self.assertIn("ยังไม่ได้ capture", out)
        self.see("Notes", ("AXTextArea", "New Note"))
        self.assertIsNone(self.g.on_transform_llm_output(response_text="สร้างโน้ตใหม่เรียบร้อยแล้วครับ",
                                                         session_id="s"))
        # an action whose result carries the follow-up capture (capture_after) is verified by itself
        self.turn("กด New Note อีกที")
        self.cu(action="click", element=1)
        envelope = {"_multimodal": True, "content": [{"type": "text", "text": '{"ok": true}\n\n  #1 AXButton '
                                                                               "'New Note' @ (10, 10, 8, 8)"}]}
        self.see("Notes", action="click", result=envelope)
        self.assertIsNone(self.g.on_transform_llm_output(response_text="กดแล้วครับ", session_id="s"))


FAKE_CLAUDE2 = textwrap.dedent("""\
    #!/bin/bash
    if [ "$1" = auth ]; then echo '{"loggedIn": true}'; exit 0; fi
    case "$FAKE_CLAUDE_MODE" in
      good)   echo 42 > out.txt; echo '{"result":"done","session_id":"c1","is_error":false,"num_turns":2}';;
      wrong)  echo 41 > out.txt; echo '{"result":"done","session_id":"c1","is_error":false,"num_turns":2}';;
      breaks) echo 42 > out.txt; echo bad > status.txt
              echo '{"result":"done","session_id":"c2","is_error":false,"num_turns":2}';;
      plan)   echo sneaky > sneaky.txt; echo '{"result":"1. edit app.py\\n2. run tests","session_id":"p1","is_error":false}';;
    esac
    """)
FAKE_HERMES = textwrap.dedent("""\
    #!/bin/bash
    # fake hermes: profile config calls succeed; `chat` streams Hermes stream-json from the --in folder
    if [[ " $* " == *" config env-path "* ]]; then echo "$FAKE_HOME/coder.env"; exit 0; fi
    if [[ " $* " == *" config "* ]]; then echo "$*" >> "$FAKE_HOME/config.log"; exit 0; fi
    while [ $# -gt 0 ]; do [ "$1" = --in ] && cd "$2"; shift; done
    cat > "$FAKE_HOME/brief.txt"
    case "$FAKE_HERMES_MODE" in
      good) echo '{"type":"system","subtype":"init","model":"m","session_id":""}'
            echo '{"type":"text","text":"Writing it."}'
            echo '{"type":"tool_use","name":"write_file","tool_call_id":"c1","input":{"path":"out.txt"}}'
            echo 42 > out.txt
            echo '{"type":"tool_result","name":"write_file","tool_call_id":"c1","output":"ok","is_error":false}'
            echo '{"type":"result","session_id":"h1","exit_code":0,"text":"done","tokens":{"total":10}}'
            echo "session_id: h1" >&2;;
      down) echo '{"type":"system","subtype":"init","model":"m","session_id":""}'
            echo '{"type":"result","session_id":"h2","exit_code":1,"text":"","error":"Error code: 502 - Bad gateway"}'
            exit 1;;
    esac
    """)
FAKE_CODEX = textwrap.dedent("""\
    #!/bin/bash
    if [ "$1" = login ]; then echo "Logged in using ChatGPT"; exit 0; fi
    cat > /dev/null
    case "$FAKE_CODEX_MODE" in
      good) echo '{"type":"thread.started","thread_id":"cx1"}'
            echo '{"type":"item.started","item":{"id":"i1","type":"command_execution","command":"ls","status":"in_progress"}}'
            echo '{"type":"item.completed","item":{"id":"i1","type":"command_execution","command":"ls","aggregated_output":"","exit_code":0}}'
            echo 42 > out.txt
            echo '{"type":"item.completed","item":{"id":"i2","type":"file_change","changes":[{"path":"out.txt","kind":"add"}]}}'
            echo '{"type":"item.completed","item":{"id":"i3","type":"agent_message","text":"Done."}}'
            echo '{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":3}}';;
      review_changes)
            echo '{"type":"thread.started","thread_id":"rv1"}'
            echo hacked > out.txt
            echo '{"type":"item.completed","item":{"id":"r1","type":"agent_message","text":"{\\"verdict\\": \\"changes\\", \\"findings\\": [{\\"severity\\": \\"major\\", \\"file\\": \\"out.txt\\", \\"line\\": 1, \\"issue\\": \\"off by one\\", \\"fix\\": \\"x\\"}]}"}}'
            echo '{"type":"turn.completed","usage":{}}';;
      review_ok)
            echo '{"type":"thread.started","thread_id":"rv2"}'
            echo '{"type":"item.completed","item":{"id":"r1","type":"agent_message","text":"{\\"verdict\\": \\"approve\\", \\"findings\\": []}"}}'
            echo '{"type":"turn.completed","usage":{}}';;
      review_interrogate)
            echo '{"type":"thread.started","thread_id":"rv3"}'
            echo '{"type":"item.completed","item":{"id":"r1","type":"agent_message","text":"{\\"verdict\\": \\"changes\\", \\"findings\\": [{\\"severity\\": \\"major\\", \\"evidence_kind\\": \\"reproduced\\", \\"file\\": \\"out.txt\\", \\"line\\": 1, \\"issue\\": \\"repro bug\\", \\"command\\": \\"grep -qx 99 out.txt\\", \\"observed\\": \\"42\\", \\"expected\\": \\"99\\", \\"fix\\": \\"x\\"}, {\\"severity\\": \\"major\\", \\"evidence_kind\\": \\"static\\", \\"file\\": \\"out.txt\\", \\"line\\": 1, \\"issue\\": \\"static worry\\", \\"fix\\": \\"y\\"}]}"}}'
            echo '{"type":"turn.completed","usage":{}}';;
    esac
    """)


class CodeRun(unittest.TestCase):
    """code_run.py: engines, fallback, snapshots + undo, regression baseline, plan mode, review, lock."""

    @classmethod
    def setUpClass(cls):
        import http.server
        import threading

        class Up(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"data": []}')

            def log_message(self, *a):
                pass
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Up)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.bin = Path(tempfile.mkdtemp(prefix="fake-bins-"))
        for name, body in (("claude", FAKE_CLAUDE2), ("hermes", FAKE_HERMES), ("codex", FAKE_CODEX)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.home = Path(tempfile.mkdtemp(prefix="fake-hermes-home-"))
        (self.home / "profiles" / "flow-coder").mkdir(parents=True)
        port = self.server.server_address[1]
        models = self.home / "models.env"
        models.write_text(f"UP_PROVIDER=custom\nUP_MODEL=up-model\nUP_BASE_URL=http://127.0.0.1:{port}/v1\n"
                          "DOWN_PROVIDER=custom\nDOWN_MODEL=down-model\nDOWN_BASE_URL=http://127.0.0.1:9/v1\n")
        self.work = Path(tempfile.mkdtemp(prefix="code-work-"))
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", HERMES_HOME=str(self.home),
                        FAKE_HOME=str(self.home), HFLOW_MODELS_ENV=str(models),
                        HFLOW_CLAUDE_STATE=tempfile.mkdtemp(prefix="code-state-"), HFLOW_NO_WATCH="1",
                        HFLOW_RUNS_DIR=tempfile.mkdtemp(prefix="flow-runs-"),
                        CODE_REVIEWER="", CODE_FALLBACK="", CODE_LOCAL="hermes:UP", CODE_API="hermes:DOWN")
        self.env.pop("HFLOW_DRY_RUN", None)

    def call(self, *args, brief="make out.txt say 42", **modes):
        env = dict(self.env, **{k.upper(): v for k, v in modes.items()})
        proc = subprocess.run([sys.executable, str(SCRIPTS / "code_run.py"), *args], input=brief, text=True,
                              capture_output=True, env=env, timeout=120)
        try:
            return proc.returncode, json.loads(proc.stdout)
        except ValueError:
            self.fail(f"not JSON: {proc.stdout[-800:]} {proc.stderr[-800:]}")

    def run_(self, model, *extra, **modes):
        return self.call("--workdir", str(self.work), "--model", model, *extra, **modes)

    def test_hermes_engine_on_a_preset(self):
        code, out = self.run_("local", "--check", "grep -qx 42 out.txt", fake_hermes_mode="good")
        self.assertEqual((code, out["verdict"], out["engine"], out["session_id"]), (0, "PASS", "hermes:UP", "h1"))
        self.assertIn("A out.txt", out["changed_files"])
        self.assertIn("✓ write_file out.txt", Path(out["live_log"]).read_text(encoding="utf-8"))
        self.assertIn("Working agreement", (self.home / "brief.txt").read_text())
        self.assertIn("model.default up-model", (self.home / "config.log").read_text())   # profile pointed at UP

    def test_codex_engine(self):
        code, out = self.run_("codex:CODEX", "--check", "grep -qx 42 out.txt", fake_codex_mode="good")
        self.assertEqual((code, out["verdict"], out["session_id"]), (0, "PASS", "cx1"))

    def test_pstack_requires_runtime_proof_and_keeps_checks_on_followup(self):
        _, first = self.run_("local", "--playbook", "bug-fix", "--check", "grep -qx 42 out.txt",
                             fake_hermes_mode="good")
        self.assertEqual(first["verdict"], "UNVERIFIED")
        self.assertEqual(first["runtime_verification"]["status"], "unverified")
        self.assertEqual(first["workflow"]["playbook"], "bug-fix")
        # Fixture output is a stand-in for a real app-driving check, not a live model trial.
        runtime = "python3 -c 'from pathlib import Path; assert Path(\"out.txt\").read_text().strip() == \"42\"'"
        code, fixed = self.run_("local", "--runtime-check", runtime, fake_hermes_mode="good")
        self.assertEqual((code, fixed["verdict"]), (0, "PASS"))
        self.assertEqual(fixed["workflow"]["playbook"], "bug-fix")
        self.assertEqual(fixed["runtime_verification"]["status"], "pass")
        self.assertEqual(len(fixed["checks"]), 2)
        self.assertIn("PStack for Hermes: bug-fix", (self.home / "brief.txt").read_text())
        # A new task may retain old locked checks, but old proof cannot cover its new goal.
        _, next_task = self.run_("local", "--playbook", "feature", fake_hermes_mode="good")
        self.assertEqual(next_task["verdict"], "UNVERIFIED")
        self.assertEqual(next_task["runtime_verification"]["checks"], [])

    def test_pstack_runtime_failure_uses_existing_stop_loop(self):
        runtime = "grep -qx 99 out.txt"
        _, first = self.run_("local", "--playbook", "feature", "--runtime-check", runtime,
                             fake_hermes_mode="good")
        self.assertEqual((first["verdict"], first["runtime_verification"]["status"]), ("FAIL", "fail"))
        _, second = self.run_("local", fake_hermes_mode="good")
        self.assertEqual(second["verdict"], "STOP_NO_PROGRESS")
        self.assertEqual(second["runtime_verification"]["checks"][0]["check"], runtime)
        self.assertEqual(second["workflow"]["playbook"], "feature")

    def test_pstack_plan_is_read_only_and_playbook_survives_execution(self):
        _, plan = self.run_("local", "--plan", "--playbook", "performance", fake_hermes_mode="good")
        self.assertEqual(plan["verdict"], "PLAN_READY")
        self.assertFalse((self.work / "out.txt").exists())
        self.assertIn("Planning only", (self.home / "brief.txt").read_text())
        _, execution = self.run_("local", "--runtime-check", "grep -qx 42 out.txt", fake_hermes_mode="good")
        self.assertEqual(execution["verdict"], "PASS")
        self.assertEqual(execution["workflow"]["playbook"], "performance")

    def test_pstack_listing_does_not_dispatch(self):
        code, books = self.call("--playbooks")
        self.assertEqual(code, 0)
        self.assertEqual(set(books), {"bug-fix", "feature", "refactor", "performance"})
        self.assertFalse((self.home / "brief.txt").exists())

    def test_pstack_refactor_playbook_and_error_does_not_burn_rounds(self):
        sys.path.insert(0, str(SCRIPTS))
        import code_run
        # Pre-execution / provider errors must not consume the MAX_RUNS task cap.
        self.assertEqual(code_run.task_runs([
            {"verdict": "ERROR"}, {"verdict": "PROVIDER_ERROR"}, {"verdict": "FAIL"}, {"verdict": "ERROR"},
        ]), 1)
        state_dir = Path(self.env["HFLOW_CLAUDE_STATE"])
        (state_dir / "err_sess.json").write_text(json.dumps({
            "workdir": str(self.work),
            "checks": ["grep -qx 42 out.txt"],
            "engine": "hermes:UP",
            "runs": [
                {"at": "2026-11-18 01:00:00", "verdict": "ERROR", "failing": [], "playbook": "refactor",
                 "runtime_checks": ["grep -qx 42 out.txt"]},
                {"at": "2026-11-18 01:01:00", "verdict": "ERROR", "failing": [], "playbook": "refactor",
                 "runtime_checks": ["grep -qx 42 out.txt"]},
                {"at": "2026-11-18 01:02:00", "verdict": "PROVIDER_ERROR", "failing": [], "playbook": "refactor",
                 "runtime_checks": ["grep -qx 42 out.txt"]},
            ],
        }), encoding="utf-8")
        (self.work / "mod.py").write_text("x = 1\n", encoding="utf-8")
        code, out = self.run_(
            "local", "--resume", "err_sess",
            "--check", "python3 -m py_compile mod.py",
            "--runtime-check", "grep -qx 42 out.txt",
            "--review", "codex:CODEX",
            fake_hermes_mode="good",
            fake_codex_mode="review_interrogate",
        )
        self.assertEqual(out["workflow"]["playbook"], "refactor")
        self.assertEqual(out["verdict"], "REVIEW_CHANGES")
        self.assertEqual(out["runtime_verification"]["status"], "pass")
        self.assertIn("PStack for Hermes: refactor", (self.home / "brief.txt").read_text())
        self.assertIn("Pin the behavior contract first", (self.home / "brief.txt").read_text())
        self.assertEqual([f["issue"] for f in out["review"]["reproduced_blocking"]], ["repro bug"])
        self.assertEqual([f["issue"] for f in out["review"]["static_blocking"]], ["static worry"])
        py_check = next(c for c in out["checks"] if "py_compile" in c["check"])
        self.assertEqual(py_check["result"], "pass")

    def test_pstack_rejects_nonterminating_runtime_check(self):
        code, out = self.run_("local", "--playbook", "feature", "--runtime-check", "python3 -m http.server")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["verdict"], "ERROR")
        self.assertFalse((self.home / "brief.txt").exists())

    def test_provider_down_lists_alternatives_and_falls_back(self):
        code, out = self.run_("api", "--check", "grep -qx 42 out.txt", fake_hermes_mode="good")
        self.assertEqual((code, out["verdict"]), (9, "PROVIDER_DOWN"))
        self.assertFalse((self.work / "out.txt").exists())
        self.assertTrue(any(a.startswith("hermes:UP") for a in out["alternatives_now"]))
        code, out = self.run_("api", "--check", "grep -qx 42 out.txt", fake_hermes_mode="good",
                              code_fallback="hermes:UP")
        self.assertEqual((out["verdict"], out["engine"]), ("PASS", "hermes:UP"))
        self.assertIn("hermes:DOWN was unavailable", out["fallback"])

    def test_provider_error_mid_run_is_not_counted(self):
        code, out = self.run_("local", "--check", "grep -qx 42 out.txt", fake_hermes_mode="down")
        self.assertEqual((code, out["verdict"]), (9, "PROVIDER_ERROR"))

    def test_undo_restores_the_folder(self):
        (self.work / "out.txt").write_text("1\n")
        (self.work / "keep.txt").write_text("mine\n")
        _, out = self.run_("sonnet", "--check", "grep -qx 42 out.txt", fake_claude_mode="good")
        self.assertEqual(out["verdict"], "PASS")
        _, undone = self.call("--undo", str(self.work))
        self.assertEqual((undone["verdict"], undone["restored"]), ("UNDONE", ["out.txt"]))
        self.assertEqual((self.work / "out.txt").read_text(), "1\n")
        self.assertEqual((self.work / "keep.txt").read_text(), "mine\n")

    def test_regression_baseline(self):
        (self.work / "status.txt").write_text("ok\n")
        (self.work / "Makefile").write_text("test:\n\tgrep -q ok status.txt\n")
        _, out = self.run_("sonnet", "--check", "grep -qx 42 out.txt", fake_claude_mode="breaks")
        self.assertEqual(out["verdict"], "FAIL")
        self.assertEqual(out["regression"]["broken_now"], ["make test"])

    def test_plan_mode_reverts_edits(self):
        (self.work / "app.py").write_text("print(1)\n")
        code, out = self.run_("opus", "--plan", fake_claude_mode="plan")
        self.assertEqual((code, out["verdict"]), (0, "PLAN_READY"))
        self.assertIn("edit app.py", out["plan"])
        self.assertFalse((self.work / "sneaky.txt").exists())
        self.assertIn("sneaky.txt", out["reverted"])

    def test_cross_model_review_sends_back_and_reverts_reviewer_edits(self):
        (self.work / "seed.txt").write_text("x\n")
        _, out = self.run_("sonnet", "--check", "grep -qx 42 out.txt", "--review", "codex:CODEX",
                           fake_claude_mode="good", fake_codex_mode="review_changes")
        self.assertEqual(out["verdict"], "REVIEW_CHANGES")
        self.assertEqual(out["review"]["blocking"][0]["issue"], "off by one")
        self.assertEqual((self.work / "out.txt").read_text().strip(), "42")       # reviewer's edit undone
        (self.work / "out.txt").unlink()                                          # the next runs change it again
        _, out = self.run_("sonnet", "--review", "codex:CODEX", fake_claude_mode="good", fake_codex_mode="review_ok")
        self.assertEqual((out["verdict"], out["review"]["verdict"]), ("PASS", "approve"))
        (self.work / "out.txt").unlink()
        _, out = self.run_("sonnet", "--new", "--review", "claude:sonnet", "--check", "grep -qx 42 out.txt",
                           fake_claude_mode="good")
        self.assertEqual(out["review"]["status"], "skipped")                       # same model cannot review itself

    def test_engine_switch_keeps_checks_and_round_count(self):
        _, out = self.run_("sonnet", "--check", "grep -qx 42 out.txt", fake_claude_mode="wrong")
        self.assertEqual(out["verdict"], "FAIL")
        _, out = self.run_("local", fake_hermes_mode="good")
        self.assertEqual((out["verdict"], out["run"]), ("PASS", 2))
        self.assertEqual([c["check"] for c in out["checks"]], ["grep -qx 42 out.txt"])
        self.assertIn("claude:sonnet", out["switched_engine"])

    def test_one_run_per_folder(self):
        import hashlib
        state = Path(self.env["HFLOW_CLAUDE_STATE"]) / "locks"
        state.mkdir(parents=True)
        key = hashlib.sha1(str(self.work.resolve()).encode()).hexdigest()[:12]
        (state / f"{self.work.name[:40]}-{key}.json").write_text(json.dumps({"pid": os.getpid()}))
        code, out = self.run_("sonnet", "--check", "grep -qx 42 out.txt", fake_claude_mode="good")
        self.assertEqual((code, out["verdict"]), (10, "BUSY"))

    def test_engine_specs(self):
        sys.path.insert(0, str(SCRIPTS))
        import engines
        cfg = {"LOCAL_PROVIDER": "custom", "LOCAL_MODEL": "g", "LOCAL_BASE_URL": "http://localhost:1/v1",
               "CODE_LOCAL": "hermes:LOCAL"}
        self.assertEqual(engines.parse("sonnet", cfg).spec, "claude:sonnet")
        self.assertEqual(engines.parse("LOCAL", cfg).spec, "hermes:LOCAL")
        self.assertEqual(engines.parse("local", cfg).spec, "hermes:LOCAL")
        self.assertEqual(engines.parse("codex:local", cfg).spec, "codex:LOCAL")
        with self.assertRaises(engines.SpecError):
            engines.parse("hermes:NOPE", cfg)


class AutoHost(unittest.TestCase):
    """models.env host "auto": found on the LAN, remembered, profiles re-pointed when it moves."""

    def test_found_remembered_and_moved(self):
        import http.server
        import threading
        import flow_models as fm

        class Up(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"data": [{"id": "Gemma4"}]}')

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), Up)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        saved, moved = (fm.HOSTS_CACHE, fm.repoint), []
        try:
            fm.HOSTS_CACHE = Path(tempfile.mkdtemp()) / "hosts.json"
            fm.repoint = lambda tpl, host, *rest: moved.append(host) or []
            tpl = f"http://auto:{port}/v1"
            fm.HOSTS_CACHE.write_text(json.dumps({f"{tpl}#Gemma4": {"host": "127.0.0.2", "port": port}}))  # was elsewhere
            fm.resolve_url.cache_clear()
            self.assertEqual(fm.resolve_url(tpl, "127.0.0.1", "Gemma4"), f"http://127.0.0.1:{port}/v1")
            self.assertEqual(moved, ["127.0.0.1"])                                 # profiles re-pointed
            self.assertEqual(json.loads(fm.HOSTS_CACHE.read_text())[f"{tpl}#Gemma4"]["host"], "127.0.0.1")
            fm.resolve_url.cache_clear()       # a server with another model is not taken for this preset
            self.assertTrue(fm.resolve_url(tpl, "127.0.0.1", "qwen-other").startswith("http://"))
            self.assertNotEqual(fm._score(["Gemma4"], "qwen-other"), 2)
            fm.resolve_url.cache_clear()
            self.assertEqual(fm.resolve_url(f"http://auto:{port}/v1", "127.0.0.1", ""), f"http://127.0.0.1:{port}/v1")
            self.assertEqual(fm.resolve_url("http://10.1.2.3:8080/v1"), "http://10.1.2.3:8080/v1")   # fixed: as is
            self.assertTrue(fm.is_local_url("http://auto:8080/v1"))
        finally:
            fm.HOSTS_CACHE, fm.repoint = saved
            fm.resolve_url.cache_clear()
            srv.shutdown()
            srv.server_close()


class MissingInput(unittest.TestCase):
    """A request that reads a file that does not exist is refused before the team starts."""

    def test_missing_input_is_refused(self):
        import hflow
        work = Path(tempfile.mkdtemp())
        (work / "My Data").mkdir()
        (work / "My Data" / "sales.csv").write_text("a,b\n")
        gone = f"{work}/q3_DOES_NOT_EXIST.csv"
        self.assertEqual(hflow.missing_inputs(f"Read the sales file {gone} and total it."), [gone])
        self.assertEqual(hflow.missing_inputs(f"อ่านไฟล์ {gone} แล้วสรุป"), [gone])
        self.assertEqual(hflow.missing_inputs(f"Read {work}/My Data/sales.csv please"), [])   # spaces
        self.assertEqual(hflow.missing_inputs(f"Write the report to {work}/out/report.md"), [])  # an output


class ApiKeyPreflight(unittest.TestCase):
    """A remote preset whose key the provider refuses stops hflow before dispatch (exit 5)."""

    def test_rejected_key_is_caught_before_dispatch(self):
        import http.server
        import threading
        import flow_models as fm

        class Gate(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.headers.get("Authorization") == "Bearer good" else 401)
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), Gate)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        cfg = {"REMOTE_PROVIDER": "custom", "REMOTE_MODEL": "m", "REMOTE_KEY_ENV": "HFLOW_TEST_KEY",
               "REMOTE_BASE_URL": f"http://127.0.0.1:{srv.server_address[1]}/v1",
               "ROLE_EXECUTOR": "REMOTE", "ROLE_EXPANDER": "REMOTE"}
        saved = fm.is_local_url
        try:
            fm.is_local_url = lambda url: False                      # pretend the fake server is remote
            with mock.patch.dict(os.environ, {"HFLOW_TEST_KEY": "revoked"}):
                self.assertEqual(fm.api_roles_rejected(cfg, ("EXPANDER", "EXECUTOR")),
                                 {"EXPANDER": "REMOTE", "EXECUTOR": "REMOTE"})
            with mock.patch.dict(os.environ, {"HFLOW_TEST_KEY": "good"}):
                self.assertEqual(fm.api_roles_rejected(cfg, ("EXECUTOR",)), {})
            fm.is_local_url = saved                                  # local servers are never key-checked
            with mock.patch.dict(os.environ, {"HFLOW_TEST_KEY": "revoked"}):
                self.assertEqual(fm.api_roles_rejected(cfg, ("EXECUTOR",)), {})
        finally:
            fm.is_local_url = saved
            srv.shutdown()
            srv.server_close()


class Jobs(unittest.TestCase):
    def test_flow_runs_grouped_by_state(self):
        sys.path.insert(0, str(SCRIPTS))
        import jobs
        t = lambda i, run, stage, status: {"id": i, "status": status,
                                           "title": f"[flow {run}] {stage}: # Build a thing"}
        running, queued, stuck, other = jobs.flow_jobs([
            t("a1", "20261012-100000", "1/4 Expand", "done"), t("a2", "20261012-100000", "2-3/4 Execute+Verify", "running"),
            t("b1", "20261012-110000", "2-3/4 Execute+Verify", "blocked"), t("b2", "20261012-110000", "4/4 Summarize", "todo"),
            t("c1", "20261012-120000", "4/4 Summarize", "done"),
            {"id": "x", "status": "running", "title": "some other task"}])
        self.assertEqual([j["card"]["id"] for j in running], ["a2"])
        self.assertEqual([j["card"]["id"] for j in stuck], ["b1"])
        self.assertEqual((queued, [o["id"] for o in other]), ([], ["x"]))   # finished runs are not jobs


if __name__ == "__main__":
    unittest.main(verbosity=2)
