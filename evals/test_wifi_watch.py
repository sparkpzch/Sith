"""Synthetic passive-watch regression cases. No radio, VM, SSH or real artifacts.

HOME is redirected to a temp dir; artifacts are faked in a sandbox dir and the live scan
cache is fed through the real wifi_scan.remember_scan/recent accessors."""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / 'plugins/aunda-parallels'


def _load(name, alias):
    spec = importlib.util.spec_from_file_location(alias, PLUGIN / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    return module


wifi_scan = _load('wifi_scan', 'wifi_scan_watch_eval')
watch = _load('wifi_watch', 'wifi_watch_eval')

NOW = time.time()


class FakeCtx:
    def get_config(self, key, default=None):
        return default


class WatchSandbox(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.artifacts = self.home / 'artifacts'
        self.artifacts.mkdir()
        self.audit = []
        wifi_scan._scans.clear()  # module-level cache: isolate tests from each other
        self._old_home = os.environ.get('HOME')
        os.environ['HOME'] = str(self.home)
        self.addCleanup(self._restore_home)
        self.ctx = FakeCtx()
        self.base = {
            '_scan': wifi_scan,
            '_artifacts_base': lambda ctx: self.artifacts,
            '_audit': lambda ctx, entry: self.audit.append(entry),
        }

    def _restore_home(self):
        if self._old_home is None:
            os.environ.pop('HOME', None)
        else:
            os.environ['HOME'] = self._old_home

    def save_capture(self, session, run_id, ts=NOW, **fields):
        target = self.artifacts / session / (run_id + '.json')
        target.parent.mkdir(exist_ok=True)
        row = {'event': 'wifi_capture', 'run_id': run_id, 'session_id': session, 'ts': ts}
        row.update(fields)
        target.write_text(json.dumps(row))
        os.utime(target, (ts, ts))

    def remember(self, session, run_id, options):
        wifi_scan.remember_scan(session, run_id, options)


class WatchStatus(WatchSandbox):
    def test_status_is_read_only_and_advertises_no_tx(self):
        result = watch.dispatch(self.base, self.ctx, {'action': 'status'}, 'sess1')
        self.assertEqual(result['status'], 'ok')
        self.assertTrue(result['read_only'])
        self.assertIn('transmit any frame', result['what_it_never_does'])
        self.assertIn('deauth anyone', result['what_it_never_does'])
        self.assertEqual(result['window_minutes']['default'], watch.DEFAULT_WINDOW_MIN)

    def test_unknown_action_is_invalid(self):
        self.assertEqual(watch.dispatch(self.base, self.ctx, {'action': 'jam'}, 'sess1'),
                         {'status': 'invalid_arguments'})


class WatchRun(WatchSandbox):
    def test_duplicate_essid_across_bssids_is_a_finding(self):
        self.save_capture('sess1', 'aaaaaa111111', bssid='aa:bb:cc:00:00:01', essid='CorpNet', channel=6)
        self.save_capture('sess1', 'bbbbbb222222', bssid='aa:bb:cc:00:00:02', essid='CorpNet', channel=11)
        result = watch.run(self.base, self.ctx, {}, 'sess1')
        self.assertEqual(result['status'], 'ok')
        self.assertTrue(result['read_only'])
        self.assertTrue(result['passive_only'])
        self.assertEqual(result['bssids_observed'], 2)
        kinds = [f['kind'] for f in result['findings']]
        self.assertIn('duplicate_essid', kinds)
        finding = next(f for f in result['findings'] if f['kind'] == 'duplicate_essid')
        self.assertEqual(finding['essid'], 'CorpNet')
        self.assertEqual(sorted(finding['bssids']), ['aa:bb:cc:00:00:01', 'aa:bb:cc:00:00:02'])
        self.assertEqual(self.audit[-1]['event'], 'wifi_watch')

    def test_locally_administered_bssid_is_flagged(self):
        self.save_capture('sess1', 'aaaaaa111111', bssid='02:11:22:33:44:55', essid='FakeCorp', channel=1)
        result = watch.run(self.base, self.ctx, {}, 'sess1')
        kinds = [f['kind'] for f in result['findings']]
        self.assertIn('suspicious_bssid', kinds)
        finding = next(f for f in result['findings'] if f['kind'] == 'suspicious_bssid')
        self.assertIn('locally-administered', finding['detail'])
        # A globally-unique first octet (bit 1 clear) is not flagged on that basis alone.
        self.save_capture('sess1', 'cccccc333333', bssid='06:11:22:33:44:55', essid='Z')  # LAA bit set
        self.save_capture('sess1', 'dddddd444444', bssid='00:11:22:33:44:55', essid='Y')
        result = watch.run(self.base, self.ctx, {'bssid': '00:11:22:33:44:55'}, 'sess1')
        self.assertNotIn('suspicious_bssid', [f['kind'] for f in result['findings']])

    def test_deauth_burst_heuristic_over_recorded_runs(self):
        for i in range(3):
            self.save_capture('sess1', f'dddddd{i:06d}', bssid='00:bb:cc:dd:ee:01', essid='X',
                              deauth=True, ts=NOW - i)
        result = watch.run(self.base, self.ctx, {}, 'sess1')
        # Deauth entries carry no 'kind'; find by the recorded-runs field.
        entry = next(f for f in result['findings'] if 'deauth_runs_recorded' in f)
        self.assertEqual(entry['bssid'], '00:bb:cc:dd:ee:01')
        self.assertEqual(entry['deauth_runs_recorded'], 3)
        self.assertEqual(entry['severity'], 'high')  # 3 within 60s
        # A single recorded run stays informational.
        self.save_capture('sess1', 'eeeeee111111', bssid='00:bb:cc:dd:ee:02', essid='Y', deauth=True)
        result2 = watch.run(self.base, self.ctx, {'bssid': '00:bb:cc:dd:ee:02'}, 'sess1')
        entry2 = next(f for f in result2['findings'] if 'deauth_runs_recorded' in f)
        self.assertEqual(entry2['severity'], 'info')

    def test_live_scan_cache_merges_with_rssi_and_channel(self):
        self.remember('sess1', 'rrrrrr111111', [
            {'bssid': 'aa:bb:cc:11:22:33', 'ssid': 'LiveNet', 'channel': 3, 'signal': -40,
             'security': 'WPA2', 'observed_at': NOW},
            {'bssid': 'aa:bb:cc:11:22:33', 'ssid': 'LiveNet', 'channel': 3, 'signal': -55,
             'security': 'WPA2', 'observed_at': NOW},
        ])
        result = watch.run(self.base, self.ctx, {}, 'sess1')
        obs = result['observations']['aa:bb:cc:11:22:33']
        self.assertEqual(obs['essid'], ['LiveNet'])
        self.assertEqual(obs['channels'], [3])
        self.assertEqual(obs['rssi_dbm'], [-55, -40])
        self.assertIn('scan_cache', obs['sources'])

    def test_window_and_session_filters_exclude_old_and_foreign_records(self):
        self.save_capture('sess1', 'aaaaaa111111', bssid='aa:bb:cc:00:00:01', essid='Old',
                          ts=NOW - 90 * 60)  # 90 min ago, default window 30
        self.save_capture('sess2', 'bbbbbb222222', bssid='aa:bb:cc:00:00:09', essid='Foreign')
        result = watch.run(self.base, self.ctx, {}, 'sess1')
        self.assertEqual(result['bssids_observed'], 0)
        # A wider window still respects session scoping.
        result2 = watch.run(self.base, self.ctx, {'window_minutes': 120}, 'sess1')
        self.assertEqual(list(result2['observations']), ['aa:bb:cc:00:00:01'])

    def test_bssid_and_essid_filters_and_malformed_input(self):
        self.save_capture('sess1', 'aaaaaa111111', bssid='aa:bb:cc:00:00:01', essid='Keep', channel=1)
        self.save_capture('sess1', 'bbbbbb222222', bssid='aa:bb:cc:00:00:02', essid='Drop', channel=6)
        result = watch.run(self.base, self.ctx, {'essid': 'keep'}, 'sess1')
        self.assertEqual(list(result['observations']), ['aa:bb:cc:00:00:01'])
        self.assertEqual(watch.run(self.base, self.ctx, {'bssid': 'not-a-mac'}, 'sess1')['status'],
                         'invalid_arguments')
        self.assertEqual(watch.run(self.base, self.ctx, {'essid': 'x' * 65}, 'sess1')['status'],
                         'invalid_arguments')
        # Out-of-range numeric args fall back to defaults instead of erroring.
        result = watch.run(self.base, self.ctx, {'window_minutes': 0, 'max_runs': 999}, 'sess1')
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['window_minutes'], watch.DEFAULT_WINDOW_MIN)

    def test_related_bssids_are_listed_as_observations(self):
        self.save_capture('sess1', 'aaaaaa111111', bssid='aa:bb:cc:00:00:01', essid='Router',
                          related_bssids=[{'bssid': 'aa:bb:cc:00:00:77', 'essid': 'Router', 'channel': 6}])
        result = watch.run(self.base, self.ctx, {}, 'sess1')
        self.assertIn('aa:bb:cc:00:00:77', result['observations'])
        self.assertIn('related_bssids', result['observations']['aa:bb:cc:00:00:77']['sources'])

    def test_max_runs_caps_artifact_reads(self):
        for i in range(6):
            self.save_capture('sess1', f'runrun{i:06d}', bssid=f'aa:bb:cc:00:00:{i:02x}', essid=f'N{i}')
        result = watch.run(self.base, self.ctx, {'max_runs': 2}, 'sess1')
        self.assertLessEqual(result['bssids_observed'], 2)

    def test_probe_tracking_empty_for_current_record_shapes(self):
        self.save_capture('sess1', 'aaaaaa111111', bssid='aa:bb:cc:00:00:01', essid='X')
        result = watch.run(self.base, self.ctx, {}, 'sess1')
        self.assertEqual(result['probe_tracking'], [])
        self.assertTrue(any('probe-request SSIDs' in limit for limit in result['limits']))


if __name__ == '__main__':
    unittest.main()
