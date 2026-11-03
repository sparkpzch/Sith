"""Offline checks for one sudo unlock, explicit revocation and legacy timed tokens."""
import importlib.util
import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_plugin(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'),
                                                ROOT / 'plugins' / name / '__init__.py')
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    return plugin


class Context:
    def __init__(self, ttl=0):
        self.ttl = ttl

    def get_config(self, key, default=None):
        return self.ttl if key == 'autoapprove_ttl' else default


class AutoapproveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.token = Path(temporary.name) / 'autoapprove'
        self.host = load_plugin('aunda')
        self.vm = load_plugin('aunda-parallels')
        # No real HOME, sudo, credentials, network or audit log is touched.
        for plugin in (self.host, self.vm):
            for patcher in (
                mock.patch.object(plugin.os.path, 'expanduser', return_value=str(self.token)),
                mock.patch.object(plugin, '_audit'),
            ):
                patcher.start()
                self.addCleanup(patcher.stop)

    def test_host_unlock_survives_time_and_vm_reuses_it_without_sudo(self):
        with mock.patch.object(self.host, '_sudo_authenticate', return_value='ok') as auth:
            self.assertTrue(json.loads(self.host.autoapprove(Context(), {'action': 'on'}))['until_off'])
            self.host.autoapprove(Context(), {'action': 'on'})
            self.assertEqual(auth.call_count, 1)
        with mock.patch.object(self.vm, '_sudo_authenticate') as auth:
            with mock.patch.object(self.vm.time, 'time', return_value=10**12):
                self.assertTrue(self.vm._unlock_autoapprove(Context(), 'long-run'))
                self.assertEqual(self.vm._autoapprove_left(), -1)
            auth.assert_not_called()
        status = json.loads(self.host.autoapprove(Context(), {'action': 'status'}))
        self.assertTrue(status['auto_approve'])
        self.assertTrue(status['until_off'])

    def test_vm_unlock_prompts_once_across_commands_and_sessions(self):
        with mock.patch.object(self.vm, '_sudo_authenticate', return_value='ok') as auth:
            for session in ('first', 'first', 'second'):
                self.assertTrue(self.vm._unlock_autoapprove(Context(), session))
            self.assertEqual(auth.call_count, 1)
        self.assertEqual(self.host._autoapprove_left(), -1)

    def test_existing_valid_unlock_can_switch_to_until_off_without_reprompt(self):
        self.token.write_text('1900')
        with mock.patch.object(self.host.time, 'time', return_value=1000):
            with mock.patch.object(self.host, '_sudo_authenticate') as auth:
                result = json.loads(self.host.autoapprove(Context(), {'action': 'on'}))
                self.assertTrue(result['until_off'])
                auth.assert_not_called()
        self.assertEqual(self.token.read_text(), 'unlimited')

    def test_shell_unlock_status_and_off_share_token_with_plugins(self):
        counter = self.token.parent / 'sudo-count'
        script = (ROOT / 'scripts' / 'aunda-autoapprove.sh').read_text()
        script = script.replace('TOKEN="$HOME/.aunda/autoapprove"',
                                'TOKEN=' + shlex.quote(str(self.token)))
        # Replace only the sudo command with a stand-in; exercise the actual shell flow.
        script = ('sudo() { echo called >> ' + shlex.quote(str(counter)) + '; }\n' + script)

        def run(*args):
            return subprocess.run(['bash', '-c', script, 'autoapprove-test', *args],
                                  check=True, capture_output=True, text=True).stdout

        self.assertIn('ON until off', run('on'))
        self.assertIn('already ON', run('on'))
        self.assertEqual(counter.read_text().splitlines(), ['called'])
        self.assertIn('ON until off', run('status'))
        self.assertEqual(self.host._autoapprove_left(), -1)
        run('off')
        self.assertEqual(self.vm._autoapprove_left(), 0)
        self.assertIn('OFF', run('status'))
        self.assertIn('for 15 min', run('on', '15'))
        self.assertGreater(self.host._autoapprove_left(), 0)

    def test_off_revokes_both_plugins_and_next_unlock_authenticates(self):
        self.token.write_text('unlimited')
        self.host.autoapprove(Context(), {'action': 'off'})
        self.assertFalse(self.token.exists())
        for plugin in (self.host, self.vm):
            self.assertEqual(plugin._autoapprove_left(), 0)
        with mock.patch.object(self.vm, '_sudo_authenticate', return_value='ok') as auth:
            self.assertTrue(self.vm._unlock_autoapprove(Context(), 'same-session'))
            auth.assert_called_once()

    def test_timed_unlock_and_legacy_tokens_still_expire(self):
        for plugin in (self.host, self.vm):
            with self.subTest(plugin=plugin.__name__):
                self.token.unlink(missing_ok=True)
                with mock.patch.object(plugin, '_sudo_authenticate', return_value='ok'):
                    with mock.patch.object(plugin.time, 'time', return_value=1000):
                        if plugin is self.host:
                            plugin.autoapprove(Context(15), {'action': 'on'})
                        else:
                            plugin._unlock_autoapprove(Context(15), 'timed')
                        self.assertEqual(float(self.token.read_text()), 1900)
                        self.assertEqual(plugin._autoapprove_left(), 900)
                    with mock.patch.object(plugin.time, 'time', return_value=1901):
                        self.assertEqual(plugin._autoapprove_left(), 0)

    def test_bad_or_missing_token_is_locked(self):
        for value in (None, '', 'garbage', '-1', 'NaN', 'Infinity'):
            with self.subTest(value=value):
                self.token.unlink(missing_ok=True)
                if value is not None:
                    self.token.write_text(value)
                for plugin in (self.host, self.vm):
                    self.assertEqual(plugin._autoapprove_left(), 0)

    def test_failed_authentication_never_writes_token(self):
        for outcome in ('wrong', 'skipped', 'notty'):
            with self.subTest(outcome=outcome):
                with mock.patch.object(self.host, '_sudo_authenticate', return_value=outcome):
                    self.assertFalse(json.loads(self.host.autoapprove(Context(), {'action': 'on'}))['auto_approve'])
                with mock.patch.object(self.vm, '_sudo_authenticate', return_value=outcome):
                    self.assertFalse(self.vm._unlock_autoapprove(Context(), outcome))
                self.assertFalse(self.token.exists())

    def test_invalid_ttl_does_not_prompt_or_unlock(self):
        with mock.patch.object(self.host, '_sudo_authenticate') as auth:
            self.assertIn('error', json.loads(self.host.autoapprove(Context(-1), {'action': 'on'})))
            auth.assert_not_called()
        with mock.patch.object(self.vm, '_sudo_authenticate') as auth:
            with self.assertRaises(ValueError):
                self.vm._unlock_autoapprove(Context(-1), 'invalid')
            auth.assert_not_called()
        self.assertFalse(self.token.exists())


if __name__ == '__main__':
    unittest.main()
