"""Native Antigravity discovery and execution gate. All CLI I/O here is synthetic."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import engines


class Antigravity(unittest.TestCase):
    def test_explicit_spec_preserves_the_model(self):
        name = " Example Model: High (Case Preserved) "
        engine = engines.parse("antigravity:" + name, {})
        self.assertEqual((engine.kind, engine.model, engine.spec, engine.cost),
                         ("antigravity", name, "antigravity:" + name, "unknown"))
        for spec in ("antigravity", "antigravity:", "antigravity:  ", "antigravity:a\nb", "antigravity:a\0b"):
            with self.subTest(spec=spec), self.assertRaises(engines.SpecError):
                engines.parse(spec, {})
        for alias, key in (("local", "CODE_LOCAL"), ("api", "CODE_API"), ("review", "CODE_REVIEWER")):
            with self.subTest(alias=alias), self.assertRaisesRegex(engines.SpecError, "explicitly"):
                engines.parse(alias, {key: "antigravity:fixture-model"})

    def test_discovery_subprocess_uses_native_metadata_only(self):
        result = subprocess.CompletedProcess([], 0, "fixture-model  Fixture Model (High)\n", "")
        with mock.patch.object(engines.shutil, "which", return_value="/fixture/agy"), \
                mock.patch.object(engines.subprocess, "run", return_value=result) as run, \
                mock.patch.dict(os.environ, {"SYNTHETIC_PROVIDER_KEY": "fixture"}):
            self.assertEqual(engines.discover_antigravity(), ("", "", {"fixture-model": "Fixture Model (High)"}))
        self.assertEqual(run.call_args.args[0], ["/fixture/agy", "models"])
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertGreater(run.call_args.kwargs["timeout"], 0)
        self.assertNotIn("SYNTHETIC_PROVIDER_KEY", run.call_args.kwargs["env"])

    def test_discovery_fails_closed_on_timeout_or_launch_error(self):
        for error in (subprocess.TimeoutExpired("agy models", 5), PermissionError()):
            with self.subTest(error=error), mock.patch.object(engines.shutil, "which", return_value="/fixture/agy"), \
                    mock.patch.object(engines.subprocess, "run", side_effect=error):
                verdict, why, catalog = engines.discover_antigravity()
                self.assertEqual((verdict, catalog), ("DISCOVERY_UNKNOWN", {}))
                self.assertTrue(why)

    def test_invalid_catalog_does_not_supply_partial_model_ids(self):
        for output in ("", "candidate  Label\nWarning: unknown output", "one  First\none  Duplicate",
                       "one  Bad\x1b[0m", "one  Bad\ufffd"):
            with self.subTest(output=output), mock.patch.object(engines.shutil, "which", return_value="/fixture/agy"), \
                    mock.patch.object(engines.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output, "")):
                verdict, _, catalog = engines.discover_antigravity()
                self.assertEqual((verdict, catalog), ("DISCOVERY_UNKNOWN", {}))

    def test_catalog_does_not_enable_any_execution_mode(self):
        catalog = {"fixture-model": "Fixture Model"}
        with mock.patch.object(engines, "discover_antigravity", return_value=("", "", catalog)):
            for name, verdict in (("fixture-model", "ENGINE_UNSUPPORTED"), ("Fixture Model", "ENGINE_UNSUPPORTED"),
                                  ("Fixture model", "MODEL_UNKNOWN")):
                engine = engines.parse("antigravity:" + name, {})
                with self.subTest(name=name):
                    self.assertEqual(engines.preflight(engine)[0], verdict)
                    for read_only in (False, True):
                        with self.assertRaisesRegex(engines.SpecError, "effective scope"):
                            engines.build(engine, "brief", Path("/tmp/project"), resume="fixture-session",
                                          read_only=read_only)


class ProbeCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="sith-doctor-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.history = self.root / "state" / "existing.json"
        self.history.parent.mkdir()
        self.history.write_bytes(b'{"runs":[{"verdict":"FAIL"}]}\n')
        self.seen = self.root / "launched"
        # These synthetic executables would leave a trace even if their output were ignored.
        for name in ("agy", "hermes", "claude", "codex", "sandbox-exec"):
            path = self.root / name
            path.write_text('#!/bin/sh\nprintf "%s\\n" "$0" >> "$HOME/launched"\nexit 0\n', encoding="utf-8")
            path.chmod(0o700)
        self.env = {"PATH": str(self.root), "HOME": str(self.root), "HERMES_HOME": str(self.root),
                    "HFLOW_MODELS_ENV": str(self.history.parent), "HFLOW_CLAUDE_STATE": str(self.history.parent),
                    "HFLOW_DRY_RUN": "1", "HFLOW_DRY_RUN_LOG": str(self.history.parent / "dry-run.jsonl")}

    def call(self, *args):
        result = subprocess.run([sys.executable, "-B", str(Path(engines.__file__).with_name("code_run.py")), *args],
                                cwd=self.root, env=self.env, timeout=10, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True)
        self.assertFalse(self.seen.exists(), "a provider or sandbox launcher was invoked")
        self.assertEqual(list(self.history.parent.iterdir()), [self.history])
        self.assertEqual(self.history.read_bytes(), b'{"runs":[{"verdict":"FAIL"}]}\n')
        return result

    def test_doctor_reports_unverified_boundary_without_starting_processes(self):
        result = self.call("--antigravity-probe", "doctor", "--model", "antigravity:Fixture Model")
        self.assertEqual(result.returncode, 9, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["verdict"], report["reason"], report["model"]),
                         ("BLOCKED", "PROVIDER_BOUNDARY_UNVERIFIED", "Fixture Model"))
        self.assertEqual(set(report["missing_evidence"]), {"whole_process_isolation", "protected_native_auth",
                                                           "synthetic_filesystem_scope", "provider_only_egress"})

    def test_probe_rejects_unsupported_modes_and_combined_operations(self):
        for args in (("plan", "--model", "antigravity:fixture"), ("edit",), ("doctor",),
                     ("doctor", "--model", "antigravity:"), ("doctor", "--model", "JEDI"),
                     ("doctor", "--model", "antigravity:fixture", "--engines"),
                     ("doctor", "--model", "antigravity:fixture", "--resume", "existing"),
                     ("doctor", "--model", "antigravity:fixture", "--workdir", str(self.root))):
            with self.subTest(args=args):
                result = self.call("--antigravity-probe", *args)
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
