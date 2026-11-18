"""Synthetic saved-evidence regression cases. No radio, VM or real artifacts."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('wifi_assess_test',
    Path(__file__).resolve().parents[1] / 'plugins/aunda-parallels/wifi_assess.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class SavedEvidence(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)

    def save(self, session, run, ts, **fields):
        target = self.base / session / (run + '.json')
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps(dict(event='wifi_capture', run_id=run, ts=ts, **fields)))

    def test_latest_capture_across_sessions_ignores_other_events_and_bad_json(self):
        self.save('one', 'abc123', 1)
        self.save('two', 'def456', 2)
        (self.base / 'two/broken.json').write_text('{')
        (self.base / 'two/other.json').write_text('{"event":"wifi_crack","ts":99}')
        result = module.assess(self.base, {})
        self.assertEqual(result['evidence']['run_id'], 'def456')
        self.assertEqual(result['skipped_records'], 1)

    def test_crash_is_not_evidence_of_pmkid_defense_and_does_not_leak_logs(self):
        self.save('one', 'abc123', 1, state='finished', cleanup='ok',
                  hash22000_ready=True, raw_tail='Aborted secret-canary')
        result = module.assess(self.base, {})
        self.assertIn('capture_backend_crashed', result['findings'])
        self.assertFalse(result['usable_hash_reported'])
        self.assertEqual(result['paths']['pmkid']['availability'], 'unknown')
        self.assertNotIn('secret-canary', json.dumps(result))

    def test_exact_filter_and_unknown_security_do_not_invent_findings(self):
        self.save('one', 'abc123', 1, bssid='02:11:22:33:44:55')
        self.save('two', 'def456', 2, bssid='02:11:22:33:44:66')
        result = module.assess(self.base, {'bssid': '02:11:22:33:44:55', 'wps': 'locked'})
        self.assertEqual(result['evidence']['run_id'], 'abc123')
        self.assertIsNone(result['evidence']['method'])
        self.assertEqual(result['paths']['wps']['availability'], 'stop_locked')
        self.assertEqual(result['paths']['handshake']['availability'], 'requires_security_classification')
        self.assertEqual(module.assess(self.base, {'run_id': 'aaa111'})['status'], 'no_saved_capture')

    def test_incomplete_handshake_and_unverified_cleanup(self):
        self.save('one', 'abc123', 1, state='canceled', handshake_captured=True)
        result = module.assess(self.base, {})
        self.assertIn('capture_incomplete', result['findings'])
        self.assertIn('adapter_restoration_unverified', result['findings'])
        self.assertIn('handshake_indicator_without_usable_hash', result['findings'])

    def test_reject_path_and_invalid_enum(self):
        for args in ({'run_id': '../secret'}, {'bssid': []}, {'security': 'WPA-anything'}):
            self.assertEqual(module.assess(self.base, args)['status'], 'invalid_arguments')


if __name__ == '__main__':
    unittest.main()
