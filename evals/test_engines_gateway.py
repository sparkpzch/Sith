"""Gateway CLI compatibility; no model calls or profile mutations."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import engines


class GatewayLaunch(unittest.TestCase):
    def test_provider_throttling_is_not_a_coding_failure(self):
        for message in ("custom is rate-limiting requests right now", "HTTP 429", "Too many requests"):
            with self.subTest(message=message):
                self.assertTrue(engines.provider_error(message))
        self.assertFalse(engines.provider_error("Unsupported gateway CLI options: --run-budget"))

    def test_new_and_resumed_commands_use_supported_options(self):
        engine = engines.Engine("hermes", "fixture", "TEST")
        for resume in ("", "owned-session"):
            cmd, body = engines.build(engine, "brief", Path("/tmp/project"), resume=resume)
            self.assertNotIn("--run-budget", cmd)
            self.assertNotIn("--no-restore-cwd", cmd)
            self.assertNotIn("--source", cmd)
            self.assertEqual(cmd[cmd.index("--in") + 1], "/tmp/project")
            self.assertEqual(cmd[cmd.index("--max-turns") + 1], "20")
            self.assertEqual(body, "brief")
            if resume:
                self.assertEqual(cmd[cmd.index("--resume") + 1], resume)

    def test_cached_route_still_sets_current_execution_budget(self):
        engine = engines.Engine("hermes", "fixture", "TEST", {"base_url": ""})
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "route.json"
            cache.write_text(json.dumps({"preset": "TEST", "model": "fixture", "base_url": ""}))
            with mock.patch.object(engines, "POINTED", cache), \
                 mock.patch.object(engines.flow_models, "config_set") as config:
                self.assertEqual(engines.point_coder(engine, timeout=1800), "")
                config.assert_called_once_with(engines.CODER_PROFILE, "agent.run_budget_seconds", "1770")
                config.reset_mock()
                engines.point_coder(engine, timeout=600)
                config.assert_called_once_with(engines.CODER_PROFILE, "agent.run_budget_seconds", "570")


if __name__ == "__main__":
    unittest.main()
