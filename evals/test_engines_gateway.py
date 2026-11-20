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

    def test_preflight_allows_non_http_hermes_provider_and_rejects_codex(self):
        info = {"provider": "antigravity-oauth", "model": "gemini-4-neon-high",
                "base_url": "agy://local", "key_env": ""}
        hermes_jedi = engines.Engine("hermes", "gemini-4-neon-high", engines.flow_models.JEDI, info)
        codex_jedi = engines.Engine("codex", "gemini-4-neon-high", engines.flow_models.JEDI, info)
        http_local = engines.Engine("hermes", "local-m", "LOCAL",
                                    {"provider": "custom", "model": "local-m",
                                     "base_url": "http://127.0.0.1:8080/v1", "key_env": ""})
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "profiles" / engines.CODER_PROFILE).mkdir(parents=True)
            with mock.patch.object(engines.flow_models, "HERMES_HOME", Path(tmp)), \
                 mock.patch.object(engines.shutil, "which", return_value="/usr/bin/fake"), \
                 mock.patch.object(engines.flow_models, "jedi_credentials_ok", return_value=True), \
                 mock.patch.object(engines, "_reachable", side_effect=AssertionError("must not HTTP-probe agy://")):
                self.assertEqual(engines.preflight(hermes_jedi), ("", ""))
                verdict, why = engines.preflight(codex_jedi)
                self.assertEqual(verdict, "ENGINE_UNSUPPORTED")
                self.assertIn("agy://local", why)
            with mock.patch.object(engines.flow_models, "HERMES_HOME", Path(tmp)), \
                 mock.patch.object(engines.shutil, "which", return_value="/usr/bin/fake"), \
                 mock.patch.object(engines, "_reachable", return_value=False):
                verdict, why = engines.preflight(http_local)
                self.assertEqual(verdict, "PROVIDER_DOWN")
                self.assertIn("http://127.0.0.1:8080/v1", why)

    def test_sync_provider_plugin_mirrors_root_plugin_to_worker_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "plugins" / "antigravity-oauth").mkdir(parents=True)
            (home / "profiles" / engines.CODER_PROFILE).mkdir(parents=True)
            with mock.patch.object(engines.flow_models, "HERMES_HOME", home), \
                 mock.patch.object(engines.flow_models, "hermes") as run_hermes:
                engines.flow_models.sync_provider_plugin(engines.CODER_PROFILE, "antigravity-oauth")
                dst = home / "profiles" / engines.CODER_PROFILE / "plugins" / "antigravity-oauth"
                self.assertTrue(dst.is_symlink())
                self.assertEqual(dst.resolve(), (home / "plugins" / "antigravity-oauth").resolve())
                run_hermes.assert_called_once_with(engines.CODER_PROFILE, "plugins", "enable", "antigravity-oauth")


if __name__ == "__main__":
    unittest.main()
