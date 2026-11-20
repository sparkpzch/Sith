import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import pstack_sync  # type: ignore[import-not-found]  # noqa: E402


class PStackSyncTests(unittest.TestCase):
    def test_parse_real_pinned_state(self):
        state = pstack_sync.parse_pinned_state()
        self.assertEqual(state["pinned_sha"], "0b46ec399d")
        self.assertEqual(state["pinned_version"], "0.15.46")
        self.assertEqual(state["blob_shas"], ["0b46ec399d"])
        self.assertGreaterEqual(state["blob_count"], 6)

    def test_classify_commit_by_files_and_title(self):
        cat, _ = pstack_sync.classify_commit(
            "feat(pstack): refine refactoring playbook",
            ["pstack/skills/poteto-mode/playbooks/refactoring.md"],
        )
        self.assertEqual(cat, "relevant")

        cat, _ = pstack_sync.classify_commit(
            "chore(pstack): tighten interrogate checks",
            ["pstack/skills/interrogate/SKILL.md"],
        )
        self.assertEqual(cat, "relevant")

        cat, _ = pstack_sync.classify_commit(
            "fix(pstack): run /statechart on native Windows (#1292)",
            ["pstack/skills/statechart/scripts/run.mjs"],
        )
        self.assertEqual(cat, "out_of_scope")

        cat, _ = pstack_sync.classify_commit(
            "chore(pstack): bump version",
            ["pstack/.cursor-plugin/plugin.json"],
        )
        self.assertEqual(cat, "version_or_meta")

        cat, _ = pstack_sync.classify_commit(
            "chore(pstack): route the Gemini seat to Gemini 4 Neon (#1283)",
            [],
        )
        self.assertEqual(cat, "out_of_scope")

    def test_build_report_up_to_date_pin_only_and_review_changes(self):
        pinned = {"pinned_sha": "2f87c854fe", "pinned_version": "0.15.34+"}

        # 1. Up to date
        r_same = pstack_sync.build_report(
            pinned,
            {
                "upstream_version": "0.15.34+",
                "head_sha": "2f87c854fe3e2fcda44ca86b46ede35aad3c46b7",
                "commits": [{"sha": "2f87c854fe3e2fcda44ca86b46ede35aad3c46b7", "title": "prev"}],
            },
        )
        self.assertTrue(r_same["up_to_date"])
        self.assertEqual(r_same["recommendation"], "up_to_date")
        self.assertEqual(r_same["commits_ahead"], 0)

        # 2. Only out-of-scope commits -> pin_only
        r_pin = pstack_sync.build_report(
            pinned,
            {
                "upstream_version": "0.15.46",
                "head_sha": "0b46ec399d55f2829e88822998f53b84944837d3",
                "commits": [
                    {
                        "sha": "0b46ec399d55f2829e88822998f53b84944837d3",
                        "title": "fix(pstack): run /statechart on native Windows (#1292)",
                        "files": ["pstack/skills/statechart/scripts/run.mjs"],
                    },
                    {
                        "sha": "dd24b6707267cd89c6621c4efc6fa91a1d0666ec",
                        "title": "chore(pstack): run the Gemini panel seat at gemini-4-neon-xhigh (#1284)",
                        "files": ["pstack/skills/council/SKILL.md"],
                    },
                    {
                        "sha": "2f87c854fe3e2fcda44ca86b46ede35aad3c46b7",
                        "title": "prev",
                    },
                ],
            },
        )
        self.assertFalse(r_pin["up_to_date"])
        self.assertEqual(r_pin["commits_ahead"], 2)
        self.assertEqual(r_pin["relevant_count"], 0)
        self.assertEqual(r_pin["recommendation"], "pin_only")

        # 3. Relevant commit present -> review_changes
        r_rev = pstack_sync.build_report(
            pinned,
            {
                "upstream_version": "0.16.0",
                "head_sha": "abcdef1234567890abcdef1234567890abcdef12",
                "commits": [
                    {
                        "sha": "abcdef1234567890abcdef1234567890abcdef12",
                        "title": "feat(pstack): update verification contract",
                        "files": ["pstack/docs/guide/06-verify-and-ship.md"],
                    },
                    {
                        "sha": "2f87c854fe3e2fcda44ca86b46ede35aad3c46b7",
                        "title": "prev",
                    },
                ],
            },
        )
        self.assertEqual(r_rev["relevant_count"], 1)
        self.assertEqual(r_rev["recommendation"], "review_changes")

    def test_outbound_allowlist_refuses_non_upstream_url(self):
        with self.assertRaises(ValueError):
            pstack_sync._default_fetch_json("https://example.com/evil.json")

    def test_cli_status_and_fixture_check(self):
        res = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "pstack_sync.py"), "--status", "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(res.stdout)
        self.assertEqual(data["pinned_sha"], "0b46ec399d")
        self.assertEqual(data["pinned_version"], "0.15.46")

        with tempfile.TemporaryDirectory() as td:
            fx = Path(td) / "fixture.json"
            fx.write_text(
                json.dumps({
                    "upstream_version": "0.15.46",
                    "head_sha": "0b46ec399d55f2829e88822998f53b84944837d3",
                    "commits": [{"sha": "0b46ec399d55f2829e88822998f53b84944837d3", "title": "fix(pstack): win"}],
                }),
                encoding="utf-8",
            )
            res2 = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "pstack_sync.py"),
                    "--check",
                    "--fixture",
                    str(fx),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            rep = json.loads(res2.stdout)
            self.assertTrue(rep["up_to_date"])
            self.assertEqual(rep["recommendation"], "up_to_date")

    def test_pin_dry_run_and_apply_on_temp_copies(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ref_copy = td_path / "pstack.md"
            rd_copy = td_path / "README.md"
            ref_copy.write_text((ROOT / "docs" / "references" / "pstack.md").read_text(encoding="utf-8"), encoding="utf-8")
            rd_copy.write_text((ROOT / "README.md").read_text(encoding="utf-8"), encoding="utf-8")
            orig_ref = ref_copy.read_text(encoding="utf-8")
            orig_rd = rd_copy.read_text(encoding="utf-8")

            # Dry run does not mutate files
            dry = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "pstack_sync.py"),
                    "--pin",
                    "1234567890abcdef",
                    "--version",
                    "0.15.99",
                    "--note",
                    "reviewed test patch",
                    "--dry-run",
                    "--ref-doc",
                    str(ref_copy),
                    "--readme",
                    str(rd_copy),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("0.15.99", dry.stdout)
            self.assertEqual(ref_copy.read_text(encoding="utf-8"), orig_ref)
            self.assertEqual(rd_copy.read_text(encoding="utf-8"), orig_rd)

            # Apply updates both files
            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "pstack_sync.py"),
                    "--pin",
                    "1234567890abcdef",
                    "--version",
                    "0.15.99",
                    "--note",
                    "reviewed test patch",
                    "--ref-doc",
                    str(ref_copy),
                    "--readme",
                    str(rd_copy),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            updated = pstack_sync.parse_pinned_state(ref_copy)
            self.assertEqual(updated["pinned_sha"], "1234567890")
            self.assertEqual(updated["pinned_version"], "0.15.99")
            self.assertEqual(updated["blob_shas"], ["1234567890"])
            self.assertIn("upstream PStack (`1234567890`, เวอร์ชัน `0.15.99`", rd_copy.read_text(encoding="utf-8"))

            # Invalid SHA fails closed
            bad = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "pstack_sync.py"),
                    "--pin",
                    "not-a-sha!",
                    "--version",
                    "0.15.99",
                    "--ref-doc",
                    str(ref_copy),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
