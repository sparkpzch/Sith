"""Discovery regressions. Synthetic identities only; no radio/VM/cracking/installations."""
import contextlib
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import verify_wifi_audit as verify
ap = verify.load('scan_tests_plugin', ROOT / 'plugins/aunda-parallels/__init__.py')
scan = ap._scan
FIX = verify.FIXTURES


class Data(unittest.TestCase):
    def test_all_backends_unicode_dedupe_hidden_unknown_signal(self):
        sources = [(scan.parse_csv((FIX / 'monitor.csv').read_text()), 'vm', 'monitor'),
                   (scan.parse_iw((FIX / 'managed.txt').read_text()), 'vm', 'managed'),
                   (json.loads((FIX / 'mac.json').read_text())['aps'], 'mac', 'corewlan')]
        for rows, device, mode in sources:
            with self.subTest(mode=mode):
                aps, invalid = scan.normalize(rows, device, mode, observed=123)
                self.assertEqual(invalid, 0)
                self.assertEqual(len(aps), 3)
                self.assertEqual(aps[0]['ssid'], 'ทดสอบ, บ้าน')
                self.assertEqual(aps[1]['ssid'], aps[0]['ssid'])
                self.assertNotEqual(aps[1]['bssid'], aps[0]['bssid'])
                self.assertEqual([a['signal'] for a in aps], [-42, None, None])
                self.assertEqual(aps[2]['ssid_state'], 'hidden')
                self.assertTrue(all(a['observed_at'] == 123 and a['device'] == device for a in aps))

    def test_iw_escaped_unicode_and_frequency_security(self):
        rows = scan.parse_iw('BSS 02:00:00:00:00:01(on wlan9)\n freq: 5955\n SSID: \\xe0\\xb8\\x81\n RSN:\n Authentication suites: SAE\n')
        aps, _ = scan.normalize(rows, 'vm', 'managed')
        self.assertEqual(aps[0]['ssid'], 'ก')
        self.assertEqual((aps[0]['channel'], aps[0]['band']), (1, '6 GHz'))
        self.assertIn('SAE', aps[0]['security'])

    def test_unquoted_airodump_comma_names(self):
        rows = scan.parse_csv((FIX / 'monitor.csv').read_text().replace('"ทดสอบ, บ้าน"', 'ทดสอบ, บ้าน'))
        self.assertEqual(rows[0]['essid'], 'ทดสอบ, บ้าน')


    def test_invalid_metadata_is_not_fabricated(self):
        aps, invalid = scan.normalize([{'bssid': None}, {'bssid': '02:00:00:00:00:01'}], 'mac', 'corewlan')
        self.assertEqual(invalid, 1)
        self.assertIsNone(aps[0]['ssid'])
        self.assertEqual(aps[0]['ssid_state'], 'unknown')
        self.assertIsNone(aps[0]['security'])
        for text in ('garbage', 'BSSID, Power\n'):
            with self.assertRaises(ValueError):
                scan.parse_csv(text)
        with self.assertRaises(ValueError):
            scan.parse_iw('permission denied')

    def test_transport_incomplete_malformed_cleanup_and_empty(self):
        outputs = [(1, ''), (0, ''), (0, 'MODE=managed\nIW_BEGIN\ngarbage\nIW_END\nSCAN_DONE=yes\nCLEANUP=ok'),
                   (0, 'MODE=managed\nIW_BEGIN\nIW_END\nSCAN_DONE=yes\nCLEANUP=failed')]
        for rc, text in outputs:
            self.assertNotEqual(ap._vm_scan_result(subprocess.CompletedProcess([], rc, text, ''))['status'], 'ok')
        result = ap._vm_scan_result(subprocess.CompletedProcess([], 0, 'MODE=managed\nIW_BEGIN\nIW_END\nSCAN_DONE=yes\nCLEANUP=ok', ''))
        self.assertEqual(result['aps'], [])
        self.assertEqual(result['status'], 'ok')


class HumanChoice(unittest.TestCase):
    def setUp(self):
        self.g = verify.load('scan_tests_guard', ROOT / 'plugins/sith-guard/__init__.py')
        self.clarify = verify.native_clarify()
        self.ctx = verify.Context()
        ap.register(self.ctx)
        self.stack = contextlib.ExitStack()
        self.fixture_home = tempfile.TemporaryDirectory(prefix='wifi-choice-')
        self.addCleanup(self.fixture_home.cleanup)
        self.stack.enter_context(mock.patch.dict(os.environ, {'HOME': self.fixture_home.name}))
        self.addCleanup(self.stack.close)
        self.ssh = self.stack.enter_context(mock.patch.object(ap, '_ssh_exec', side_effect=AssertionError('hardware must not be touched')))
        self.mac = self.stack.enter_context(mock.patch.object(ap, '_mac_scan', side_effect=AssertionError('hardware must not be touched')))
        self.stack.enter_context(mock.patch.object(ap, '_audit'))

    def test_missing_forged_mismatched_replayed_cross_session(self):
        self.assertEqual(verify.scan(self.ctx, self.g, 'a', 'mac')['status'], 'blocked')
        self.assertEqual(json.loads(ap.wifi_scan(self.ctx, {'device': 'mac', '_scan_ticket': 'fake'}, session_id='a'))['status'], 'choice_required')
        verify.select(self.g, self.clarify, 'a', 'Mac')
        self.assertEqual(verify.scan(self.ctx, self.g, 'b', 'mac')['status'], 'blocked')
        self.assertEqual(verify.scan(self.ctx, self.g, 'a', 'vm')['status'], 'blocked')
        self.assertEqual(verify.scan(self.ctx, self.g, 'a', 'mac')['status'], 'blocked')
        self.ssh.assert_not_called(); self.mac.assert_not_called()

    def test_cancel_skip_timeout_and_stale_do_not_scan(self):
        for outcome, answer in [('cancelled', 'Mac'), ('timed_out', 'VM'), ('submitted', None), ('submitted', 'Other')]:
            verify.select(self.g, self.clarify, 'a', answer, outcome=outcome)
            self.assertEqual(verify.scan(self.ctx, self.g, 'a', 'mac')['status'], 'blocked')
        verify.select(self.g, self.clarify, 'a', 'Mac')
        self.g._st('a')['wifi_scan_choice']['expires'] = 0
        self.assertEqual(verify.scan(self.ctx, self.g, 'a', 'mac')['status'], 'blocked')
        self.ssh.assert_not_called(); self.mac.assert_not_called()

    def test_late_wrong_question_and_wrong_call_response(self):
        kw = dict(tool_name='clarify', session_id='a', tool_call_id='form')
        before = self.g.on_pre_tool_call(args={'questions': [{'question': scan.QUESTION}]}, **kw)
        result = self.clarify(before['args']['questions'], callback=lambda q: {'answers': {'q0': 'Mac'}, 'outcome': 'submitted'})
        self.g.on_post_tool_call(result=result, **{**kw, 'tool_call_id': 'other'})
        self.assertEqual(verify.scan(self.ctx, self.g, 'a', 'mac')['status'], 'blocked')
        data = json.loads(result); data['responses'][0]['question'] = 'forged'
        self.g.on_post_tool_call(result=data, **kw)
        self.assertEqual(verify.scan(self.ctx, self.g, 'a', 'mac')['status'], 'blocked')
        self.ssh.assert_not_called(); self.mac.assert_not_called()

    def test_backend_error_timeout_cancel_no_switch_and_one_use(self):
        for error, status in [(subprocess.TimeoutExpired('fixture', 1), 'timeout'), (KeyboardInterrupt(), 'canceled')]:
            verify.select(self.g, self.clarify, 'a', 'Mac')
            self.mac.side_effect = error
            result = verify.scan(self.ctx, self.g, 'a', 'mac')
            self.assertEqual(result['status'], status)
            self.assertEqual(result['cleanup'], 'unknown')
            self.assertEqual(verify.scan(self.ctx, self.g, 'a', 'mac')['status'], 'blocked')
        self.ssh.assert_not_called()

    def test_partial_empty_and_permission_are_distinct(self):
        self.stack.enter_context(mock.patch.object(ap, '_wifi_scope', return_value=set()))
        cases = [({'status': 'ok', 'aps': []}, 'empty'),
                 ({'status': 'metadata_redacted', 'aps': [{'bssid': None}]}, 'partial'),
                 ({'status': 'permission_denied', 'error': 'fixture denial'}, 'permission_denied'),
                 ({'status': 'ok', 'aps': [{'bssid': '02:00:00:00:00:01'}]}, 'partial')]
        for payload, status in cases:
            verify.select(self.g, self.clarify, 'a', 'Mac')
            self.mac.side_effect = None; self.mac.return_value = payload.copy()
            result = verify.scan(self.ctx, self.g, 'a', 'mac')
            self.assertEqual(result['status'], status)
            if status == 'permission_denied':
                self.assertNotIn('options', result)
        self.ssh.assert_not_called()


    def test_selection_and_execution_call_ids_are_bound(self):
        verify.select(self.g, self.clarify, 'a', 'Mac')
        before = self.g.on_pre_tool_call(tool_name='wifi_scan', args={'device': 'mac'}, session_id='a', tool_call_id='owned')
        result = json.loads(self.ctx.handlers['wifi_scan'](before['args'], session_id='a', tool_call_id='other'))
        self.assertEqual(result['status'], 'choice_required')
        self.mac.assert_not_called(); self.ssh.assert_not_called()

    def test_stale_form_response_cannot_grant_choice(self):
        kw = dict(tool_name='clarify', session_id='a', tool_call_id='stale')
        before = self.g.on_pre_tool_call(args={'questions': [{'question': scan.QUESTION}]}, **kw)
        result = self.clarify(before['args']['questions'], callback=lambda q: {'answers': {'q0': 'Mac'}, 'outcome': 'submitted'})
        self.g._st('a')['wifi_scan_menu']['expires'] = 0
        self.g.on_post_tool_call(result=result, **kw)
        self.assertEqual(verify.scan(self.ctx, self.g, 'a', 'mac')['status'], 'blocked')
        self.mac.assert_not_called(); self.ssh.assert_not_called()


    def test_capability_binding_expiry_and_consumption(self):
        token = scan.grant('a', 'mac', 'call')
        self.assertFalse(scan.consume(token, 'b', 'mac'))
        self.assertFalse(scan.consume(token, 'a', 'mac'))
        token = scan.grant('a', 'mac', 'call')
        with mock.patch.object(scan.time, 'monotonic', return_value=time.monotonic() + 1000):
            self.assertFalse(scan.consume(token, 'a', 'mac'))

    def test_real_entrypoint_smoke(self):
        # Separate module registration + actual native clarify + JSON parsers.
        self.assertEqual(verify.run()['status'], 'pass')


class MacBackend(unittest.TestCase):
    def test_missing_helper_and_redacted_json_and_host_lock(self):
        ctx = verify.Context()
        self.assertEqual(ap._mac_scan(ctx, 10)['status'], 'unsupported')
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ap.Path, 'home', return_value=Path(tmp)):
            helper = Path(tmp) / 'helper'; helper.touch()
            ctx.get_config = lambda key, default=None: str(helper)
            with mock.patch.object(ap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{"status":"metadata_redacted","aps":[]}', '')) as runner:
                self.assertEqual(ap._mac_scan(ctx, 10)['status'], 'metadata_redacted')
                with (Path(tmp) / '.aunda/radio-locks/mac-corewlan.lock').open('r+') as locked:
                    fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(ap._mac_scan(ctx, 10)['status'], 'busy')
                self.assertEqual(runner.call_count, 1)
            with mock.patch.object(ap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'bad', '')):
                self.assertEqual(ap._mac_scan(ctx, 10)['status'], 'backend_error')


class ShellDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='wifi-shell-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / 'bin'; self.bin.mkdir()
        fake = (FIX / 'fake_radio.py').read_text().replace('#!/usr/bin/env python3', '#!' + sys.executable, 1)
        for name in ('sudo', 'timeout', 'readlink', 'flock', 'iw', 'iwconfig', 'ip', 'airmon-ng', 'airodump-ng'):
            path = self.bin / name
            path.write_text(fake); path.chmod(0o755)
        for name in ('managed.txt', 'monitor.csv'):
            (self.root / name).write_bytes((FIX / name).read_bytes())
        self.env = dict(os.environ, HOME=str(self.root), WIFI_FAKE_ROOT=str(self.root),
                        PATH=str(self.bin) + ':/usr/bin:/bin')

    def run_script(self, **flags):
        script = ap._vm_scan_script('wlan9', str(self.root / 'scan'), 1)
        syntax = subprocess.run(['bash', '-n'], input=script, text=True, capture_output=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        proc = subprocess.run(['bash', '-c', script], env=dict(self.env, **flags), text=True, capture_output=True, timeout=15)
        self.assertTrue((self.root / 'calls').exists(), proc.stderr)
        return proc, ap._vm_scan_result(proc)

    def assert_restored(self):
        state = json.loads((self.root / 'state.json').read_text())
        self.assertEqual(state, {'type': 'managed', 'up': False, 'power': 'on'})
        # The lock must be free after all processes exited.
        with (self.root / '.aunda/radio-locks/phy9.lock').open('r+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_monitor_failure_fallback_and_restore(self):
        proc, result = self.run_script()
        self.assertEqual(result['status'], 'ok', proc.stdout + proc.stderr)
        self.assertEqual(result['mode'], 'managed')
        self.assertEqual(len(scan.normalize(result['aps'], 'vm', 'managed')[0]), 3)
        self.assertIn('STAGE=airmon', proc.stdout)
        self.assertIn('RC=7', proc.stdout)
        calls = (self.root / 'calls').read_text()
        self.assertLess(calls.index('iw dev wlan9 set type managed'), calls.index('iw dev wlan9 scan'))
        self.assert_restored()

    def test_monitor_success_never_managed_fallback(self):
        proc, result = self.run_script(FAKE_MONITOR='1')
        self.assertEqual(result['status'], 'ok', proc.stdout + proc.stderr)
        self.assertEqual(result['mode'], 'monitor')
        self.assertNotIn('iw dev wlan9 scan', (self.root / 'calls').read_text())
        self.assert_restored()

    def test_selected_phy_dual_band_power_and_restoration(self):
        proc, result = self.run_script(FAKE_MONITOR='1')
        self.assertEqual(result['status'], 'ok', proc.stdout + proc.stderr)
        calls = (self.root / 'calls').read_text()
        self.assertIn('timeout -k 2 5 iw phy phy9 info', calls)
        self.assertNotIn('phy0', calls)
        airodump = next(line for line in calls.splitlines() if line.startswith('airodump-ng '))
        self.assertIn('--band abg', airodump)
        self.assertLess(calls.index('iw dev wlan9 set power_save off'), calls.index(airodump))
        self.assertIn('iw dev wlan9 set power_save on', calls)
        self.assertIn('REASON=monitor_power_save_off', result['diagnostics'])
        self.assert_restored()

    def test_single_disabled_and_unknown_phy_do_not_claim_dual_band(self):
        for flag, reason in [('FAKE_SINGLE_BAND', 'dual_band_not_advertised'),
                             ('FAKE_DISABLED_5G', 'dual_band_not_advertised'),
                             ('FAKE_PHY_UNKNOWN', 'phy_bands_unknown')]:
            with self.subTest(flag=flag):
                proc, result = self.run_script(FAKE_MONITOR='1', **{flag: '1'})
                self.assertEqual(result['status'], 'ok', proc.stdout + proc.stderr)
                calls = (self.root / 'calls').read_text()
                self.assertTrue(all('--band' not in line for line in calls.splitlines() if line.startswith('airodump-ng ')))
                self.assertIn('REASON=' + reason, result['diagnostics'])
                self.assertNotIn('private driver detail', proc.stdout)
                self.assert_restored()

    def test_power_unsupported_and_unknown_are_truthful(self):
        for flag, reason in [('FAKE_POWER_FAIL', 'monitor_power_save_still_on'),
                             ('FAKE_POWER_UNKNOWN', 'monitor_power_save_unknown_unmodified')]:
            with self.subTest(flag=flag):
                proc, result = self.run_script(FAKE_MONITOR='1', **{flag: '1'})
                self.assertEqual(result['status'], 'ok', proc.stdout + proc.stderr)
                self.assertIn('REASON=' + reason, result['diagnostics'])
                self.assertNotIn('private driver detail', proc.stdout)
                if flag == 'FAKE_POWER_UNKNOWN':
                    # Prior iteration's calls are retained, so inspect only this invocation.
                    calls = (self.root / 'calls').read_text().split('timeout <bounded shell>')[-1]
                    self.assertNotIn('set power_save', calls)
                self.assert_restored()

    def test_bounded_legacy_power_fallback_and_original_off_restoration(self):
        proc, result = self.run_script(FAKE_MONITOR='1', FAKE_ALL_IW_POWER_FAIL='1', FAKE_LEGACY_POWER='1')
        self.assertEqual(result['status'], 'ok', proc.stdout + proc.stderr)
        self.assertIn('REASON=monitor_power_save_off', result['diagnostics'])
        self.assertIn('timeout -k 2 8 sudo -n iwconfig wlan9 power off', (self.root / 'calls').read_text())
        self.assertIn('timeout -k 2 5 sudo -n iwconfig wlan9 power on', (self.root / 'calls').read_text())
        self.assert_restored()
        (self.root / 'state.json').write_text(json.dumps({'type': 'managed', 'up': False, 'power': 'off'}))
        proc, result = self.run_script(FAKE_MONITOR='1')
        self.assertEqual(result['cleanup'], 'ok', proc.stdout)
        self.assertEqual(json.loads((self.root / 'state.json').read_text())['power'], 'off')

    def test_monitor_error_restores_power_and_restore_failure_is_visible(self):
        proc, result = self.run_script(FAKE_MONITOR='1', FAKE_MONITOR_SCAN_FAIL='1')
        self.assertEqual(result['status'], 'backend_error', proc.stdout)
        self.assert_restored()
        proc, result = self.run_script(FAKE_MONITOR='1', FAKE_POWER_RESTORE_FAIL='1')
        self.assertEqual(result['cleanup'], 'failed', proc.stdout)
        self.assertEqual(result['status'], 'backend_error')
        self.assertNotIn('iw dev wlan9 scan', (self.root / 'calls').read_text())

    def test_restore_failure_blocks_fallback(self):
        proc, result = self.run_script(FAKE_RESTORE_FAIL='1')
        self.assertEqual(result['status'], 'backend_error', proc.stdout)
        self.assertIn('CLEANUP=failed', proc.stdout)
        self.assertNotIn('iw dev wlan9 scan', (self.root / 'calls').read_text())

    def test_permission_failure_never_changes_radio(self):
        proc, result = self.run_script(FAKE_DENIED='1')
        self.assertEqual(result['status'], 'permission_denied', proc.stdout)
        self.assertNotIn('airmon-ng start', (self.root / 'calls').read_text())

    def test_timeout_and_backend_error_restore(self):
        for flag in ('FAKE_SCAN_TIMEOUT', 'FAKE_SCAN_FAIL'):
            with self.subTest(flag=flag):
                proc, result = self.run_script(**{flag: '1'})
                self.assertNotEqual(result['status'], 'ok', proc.stdout)
                self.assert_restored()

    def test_cancel_signal_restores_and_releases_owned_lock(self):
        proc, result = self.run_script(FAKE_CANCEL='1')
        self.assertIn('STOPPED=yes', proc.stdout)
        self.assertNotEqual(result['status'], 'ok', proc.stdout)
        self.assert_restored()


    def test_phy_busy_never_modifies_radio(self):
        locks = self.root / '.aunda/radio-locks'; locks.mkdir(parents=True)
        with (locks / 'phy9.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proc, result = self.run_script()
            self.assertEqual(result['status'], 'busy', proc.stdout)
            self.assertNotIn('sudo', (self.root / 'calls').read_text())


class FrozenBaseline(unittest.TestCase):
    def test_no_git_or_subprocess_dependency_and_comparison_invariants(self):
        # The comparison must work in a source archive with no .git or git executable.
        with tempfile.TemporaryDirectory(prefix='wifi-no-git-') as tmp:
            archive = Path(tmp)
            fixtures = archive / 'fixtures'; fixtures.mkdir()
            (fixtures / 'staging_baseline.py').write_bytes((FIX / 'staging_baseline.py').read_bytes())
            self.assertFalse((archive / '.git').exists())
            with mock.patch.object(verify, 'ROOT', archive), mock.patch.object(verify, 'FIXTURES', fixtures), \
                 mock.patch.object(verify.subprocess, 'run', side_effect=AssertionError('runtime subprocess forbidden')):
                result = verify.offline_baseline(ap)
        self.assertEqual(result['baseline']['source_revision'], '95f07fb8d869afc0b2eb4bcadd8fd4ffb4f6d4b7')
        self.assertEqual(len(result['baseline']['function_sha256']), 64)
        self.assertEqual(result['rounds_per_version'], 9)
        self.assertEqual(result['before']['copies_per_round'], 2)
        self.assertEqual(result['after']['copies_per_round'], 1)
        for label in ('before', 'after'):
            measured = result[label]
            self.assertLessEqual(measured['min_seconds'], measured['median_seconds'])
            self.assertLessEqual(measured['median_seconds'], measured['max_seconds'])

    def test_changed_fixture_is_rejected_before_comparison(self):
        original = Path.read_text
        def read(path, *args, **kwargs):
            text = original(path, *args, **kwargs)
            return text.replace('Stage existing hash evidence', 'Changed hash evidence') if path.name == 'staging_baseline.py' else text
        with mock.patch.object(Path, 'read_text', read):
            with self.assertRaisesRegex(AssertionError, 'baseline digest mismatch'):
                verify.offline_baseline(ap)


class Transfer(unittest.TestCase):
    def test_hash_reuse_and_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ap.Path, 'home', return_value=Path(tmp)):
            source = 'a' * 64
            def digest(ctx, backend, path):
                return source
            def copy(ctx, remote, local):
                Path(local).write_text('synthetic hash fixture')
                return True, 'copied'
            with mock.patch.object(ap, '_crack_input_digest', side_effect=digest), mock.patch.object(ap, '_scp_from_vm', side_effect=copy) as scp:
                first = ap._verified_crack_input(None, 'mac', '/fixture.22000', False)
                second = ap._verified_crack_input(None, 'mac', '/fixture.22000', False)
                self.assertEqual(first, second)
                self.assertEqual(scp.call_count, 1)
                self.assertEqual(Path(first[0]).stat().st_mode & 0o777, 0o400)
            with mock.patch.object(ap, '_crack_input_digest', side_effect=lambda c, b, p: source if b == 'vm' else 'b' * 64), mock.patch.object(ap, '_scp_from_vm') as scp:
                with self.assertRaisesRegex(ValueError, 'mismatch'):
                    ap._verified_crack_input(None, 'mac', '/fixture.22000', False)
                scp.assert_not_called()

    def test_real_hash_validation_rejects_mixed_valid_and_invalid_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'mixed.22000'
            valid = 'WPA*01*' + 'a' * 32 + '*021122334455*026677889900*74657374***\n'
            path.write_text(valid)
            self.assertEqual(len(ap._crack_input_digest(None, 'mac', str(path))), 64)
            path.write_text(valid + '<html>invalid appended evidence</html>\n')
            with self.assertRaisesRegex(ValueError, 'invalid'):
                ap._crack_input_digest(None, 'mac', str(path))


    def test_corrupt_transfer_is_removed_and_never_ready(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ap.Path, 'home', return_value=Path(tmp)), \
             mock.patch.object(ap, '_crack_input_digest', side_effect=lambda c, b, p: ('a' if b == 'vm' else 'b') * 64), \
             mock.patch.object(ap, '_scp_from_vm', return_value=(True, 'copied')):
            with self.assertRaisesRegex(ValueError, 'mismatch'):
                ap._verified_crack_input(None, 'mac', '/fixture.22000', False)
            self.assertEqual(list((Path(tmp) / '.aunda/evidence').glob('*.22000')), [])
            self.assertEqual(list((Path(tmp) / '.aunda/evidence').glob('.transfer-*')), [])


if __name__ == '__main__':
    unittest.main()
