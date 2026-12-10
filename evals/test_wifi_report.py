"""Synthetic preflight/report/prune regression cases. No radio, VM, SSH or real artifacts.

HOME is redirected to a temp dir so wifi_state.directory() and report saving stay inside the
sandbox; every base helper the report module needs is faked here (scope, audit, mac hashcat)."""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / 'plugins/aunda-parallels'


def _load(name, alias):
    spec = importlib.util.spec_from_file_location(alias, PLUGIN / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    return module


wifi_scan = _load('wifi_scan', 'wifi_scan_report_eval')
wifi_state = _load('wifi_state', 'wifi_state_report_eval')
report = _load('wifi_report', 'wifi_report_eval')

OLD = time.time() - 45 * 86400  # 45 days ago: older than every cutoff used below


class FakeCtx:
    def __init__(self, configs=None):
        self.configs = configs or {}

    def get_config(self, key, default=None):
        return self.configs.get(key, default)


class ReportSandbox(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.artifacts = self.home / 'artifacts'
        self.artifacts.mkdir()
        self.audit = []
        self._old_home = os.environ.get('HOME')
        os.environ['HOME'] = str(self.home)
        self.addCleanup(self._restore_home)
        self.ctx = FakeCtx()
        self.base = {
            '_state': wifi_state,
            '_scan': wifi_scan,
            'uuid': uuid,
            '_artifacts_base': lambda ctx: self.artifacts,
            '_wifi_scope': lambda: {'aa:bb:cc:dd:ee:ff'},
            '_wifi_authorized': lambda bssid, essid: (True, 'authorized (target in wifi-scope)'),
            '_is_bssid': lambda s: bool(s and len(s.strip()) == 17 and s.strip().count(':') == 5),
            '_external_mode': lambda ctx: 'online',
            '_mac_hashcat': lambda ctx: ('/no/such/hashcat', ''),
            '_vm_reachable': lambda ctx: (False, 'not probed in eval'),
            '_ssh_exec': lambda ctx, command, timeout: self._fail_ssh(),
            '_audit': lambda ctx, entry: self.audit.append(entry),
            '_action_plan': lambda kind, start, description: {
                'approval_kind': kind, 'plan_id': start.get('plan_id') or uuid.uuid4().hex[:12],
                'start_args': start, 'confirmation': description},
        }

    def _restore_home(self):
        if self._old_home is None:
            os.environ.pop('HOME', None)
        else:
            os.environ['HOME'] = self._old_home

    def _fail_ssh(self):
        raise AssertionError('preflight depth=local must never SSH')

    def save_artifact(self, session, run_id, ts=OLD, **fields):
        target = self.artifacts / session / (run_id + '.json')
        target.parent.mkdir(exist_ok=True)
        row = {'event': 'wifi_capture', 'run_id': run_id, 'ts': ts}
        row.update(fields)
        target.write_text(json.dumps(row))
        os.utime(target, (ts, ts))

    def save_job(self, run_id, state='finished', tool='wifi_capture', session='sess1', updated=OLD):
        path = wifi_state.directory('jobs') / (run_id + '.json')
        row = {'schema': 1, 'run_id': run_id, 'session': session, 'tool': tool,
               'backend': 'vm', 'state': state, 'updated_at': updated, 'cleanup': 'ok'}
        with wifi_state.locked(path):
            wifi_state.write(path, row)
        os.utime(path, (updated, updated))

    def touch_old(self, path, ts=OLD):
        os.utime(path, (ts, ts))


class Preflight(ReportSandbox):
    def test_empty_scope_fails_closed_and_local_depth_never_sshes(self):
        self.base['_wifi_scope'] = lambda: set()
        result = report.preflight(self.base, self.ctx, {'depth': 'local'}, 'sess1')
        self.assertEqual(result['status'], 'not_ready')
        self.assertTrue(result['read_only'])
        scope = next(c for c in result['checks'] if c['check'] == 'scope')
        self.assertEqual(scope['status'], 'fail')
        self.assertFalse(result['ready_for']['scope_authorized'])
        self.assertFalse(result['ready_for']['vm_backend'] == 'ready')
        self.assertEqual(self.audit[-1]['event'], 'wifi_preflight')

    def test_ready_scope_warns_on_missing_mac_tools_and_audits(self):
        result = report.preflight(self.base, self.ctx, {}, 'sess1')
        self.assertIn(result['status'], ('ready', 'ready_with_warnings'))
        statuses = {c['check']: c['status'] for c in result['checks']}
        self.assertEqual(statuses['scope'], 'ok')
        self.assertEqual(statuses['mac_hashcat'], 'warn')  # /no/such/hashcat
        self.assertEqual(statuses['external_data'], 'ok')
        self.assertTrue(result['ready_for']['scope_authorized'])
        self.assertFalse(result['ready_for']['mac_crack'])

    def test_target_authorization_and_invalid_depth(self):
        self.base['_wifi_authorized'] = lambda bssid, essid: (False, 'NOT in wifi-scope')
        result = report.preflight(self.base, self.ctx, {'target': 'AA:BB:CC:DD:EE:FF', 'depth': 'local'}, 'sess1')
        target = next(c for c in result['checks'] if c['check'] == 'target_authorization')
        self.assertEqual(target['status'], 'fail')
        self.assertEqual(result['status'], 'not_ready')
        self.assertEqual(report.preflight(self.base, self.ctx, {'depth': 'deep'}, 'sess1'),
                         {'status': 'invalid_arguments'})


class BuildReport(ReportSandbox):
    def test_markdown_report_lists_runs_saves_copy_and_never_leaks_raw_fields(self):
        self.save_artifact('sess1', 'aaaaaa111111', bssid='02:11:22:33:44:55', essid='TestNet',
                           state='finished', cleanup='ok', hash22000_ready=True, method='handshake',
                           capture_22000='/tmp/aunda_wifi/x.22000', raw_tail='TOPSECRET-CANARY')
        self.save_artifact('sess1', 'bbbbbb222222', event='wifi_scan', ts=OLD - 10)
        result = report.report(self.base, self.ctx, {'title': 'Eng X', 'findings': ['weak key observed'],
                                                     'include_handshake': True}, 'sess1')
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['run_count'], 2)
        self.assertTrue(result['saved_path'])
        self.assertIn('aaaaaa111111', result['content'])
        self.assertIn('weak key observed', result['content'])
        self.assertIn('Operator-reported findings', result['content'])
        self.assertNotIn('TOPSECRET-CANARY', result['content'])
        saved = Path(result['saved_path'])
        self.assertTrue(saved.is_file())
        self.assertEqual(saved.read_text(), result['content'])
        self.assertEqual(self.audit[-1]['event'], 'wifi_report')

    def test_json_format_filters_and_no_match(self):
        self.save_artifact('sess1', 'aaaaaa111111', bssid='02:11:22:33:44:55')
        self.save_artifact('sess2', 'cccccc333333', bssid='02:11:22:33:44:66')
        result = report.report(self.base, self.ctx, {'format': 'json', 'bssid': '02:11:22:33:44:55'}, 'sess1')
        data = json.loads(result['content']) if isinstance(result['content'], str) else result['content']
        self.assertEqual(data['run_count'], 1)
        self.assertEqual(data['runs'][0]['run_id'], 'aaaaaa111111')
        self.assertEqual(report.report(self.base, self.ctx, {'run_id': 'dddddd444444'}, 'sess1')['status'],
                         'no_matching_runs')
        self.assertEqual(report.report(self.base, self.ctx, {'format': 'pdf'}, 'sess1')['status'],
                         'invalid_arguments')

    def test_bssid_filter_rejects_malformed_without_crashing(self):
        self.save_artifact('sess1', 'aaaaaa111111')
        result = report.report(self.base, self.ctx, {'bssid': 'not-a-mac'}, 'sess1')
        self.assertEqual(result['status'], 'ok')  # malformed filter ignored, run still listed
        self.assertEqual(result['run_count'], 1)


class Prune(ReportSandbox):
    def seed(self):
        # Expired, unprotected records of every kind.
        cap_old = self.home / '.aunda' / 'cap-aaaaaa111111.json'
        cap_old.parent.mkdir(parents=True)
        cap_old.write_text('{}')
        self.touch_old(cap_old)
        cap_new = self.home / '.aunda' / 'cap-cccccc333333.json'
        cap_new.write_text('{}')
        self.save_artifact('sess1', 'dddddd444444', bssid='02:11:22:33:44:55')
        self.save_job('eeeeee555555', state='capturing')          # non-terminal -> protected
        self.save_job('ffffff666666', state='finished')           # terminal -> prunable
        evidence = wifi_state.directory('evidence') / 'digest1'
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text('x' * 64)
        self.touch_old(evidence)
        crack = wifi_state.directory('crack') / 'crack-aaaaaa111111'
        crack.mkdir(parents=True)
        (crack / 'status.json').write_text('{}')
        self.touch_old(crack)
        return cap_old, cap_new

    def test_status_lists_expired_and_protects_non_terminal_runs(self):
        cap_old, cap_new = self.seed()
        result = report.prune(self.base, self.ctx, {'action': 'status', 'older_than': 30}, 'sess1')
        self.assertEqual(result['status'], 'ok')
        self.assertTrue(result['read_only'])
        kinds = {item['kind'] for item in result['items']}
        self.assertIn('cap_meta', kinds)
        listed_runs = {item.get('run_id') for item in result['items']}
        self.assertIn('aaaaaa111111', listed_runs)   # cap + crack dir
        self.assertIn('dddddd444444', listed_runs)   # artifact
        self.assertIn('ffffff666666', listed_runs)   # terminal job
        self.assertNotIn('eeeeee555555', listed_runs)  # non-terminal job protected
        self.assertIn('eeeeee555555', result['protected_runs'])
        self.assertTrue(cap_old.exists() and cap_new.exists())  # status deletes nothing
        self.assertEqual(self.audit[-1]['event'], 'wifi_prune')

    def test_dry_run_previews_without_deleting(self):
        cap_old, _cap_new = self.seed()
        result = report.prune(self.base, self.ctx, {'action': 'prune', 'older_than': 30, 'dry_run': True}, 'sess1')
        self.assertTrue(result['dry_run'])
        self.assertTrue(cap_old.exists())
        self.assertIn('Real deletion needs', result['limits'])

    def test_real_prune_without_ticket_returns_exact_plan(self):
        self.seed()
        result = report.prune(self.base, self.ctx, {'action': 'prune', 'older_than': 30, 'dry_run': False}, 'sess1')
        self.assertEqual(result['approval_kind'], 'prune')
        self.assertEqual(result['start_args']['action'], 'prune')
        self.assertEqual(result['start_args']['older_than'], 30)
        self.assertFalse(result['start_args']['dry_run'])

    def test_confirmed_prune_deletes_only_expired_unprotected_records(self):
        cap_old, cap_new = self.seed()
        audit_log = self.artifacts / 'audit.jsonl'
        audit_log.write_text('{"event":"wifi_capture"}\n')
        self.touch_old(audit_log)
        clean = {'action': 'prune', 'older_than': 30, 'dry_run': False}
        token = wifi_scan.action_grant('sess1', 'wifi_prune', clean)
        result = report.prune(self.base, self.ctx, {**clean, '_approval_ticket': token}, 'sess1')
        self.assertEqual(result['status'], 'pruned')
        self.assertFalse(cap_old.exists())                      # expired cap meta deleted
        self.assertTrue(cap_new.exists())                       # fresh cap meta kept
        self.assertFalse((self.artifacts / 'sess1' / 'dddddd444444.json').exists())
        self.assertTrue((wifi_state.directory('jobs') / 'eeeeee555555.json').exists())   # protected
        self.assertFalse((wifi_state.directory('jobs') / 'ffffff666666.json').exists())  # terminal
        self.assertFalse((wifi_state.directory('crack') / 'crack-aaaaaa111111').exists())
        self.assertFalse((wifi_state.directory('evidence') / 'digest1').exists())
        # Never-touched anchors survive: the audit log is outside the prune inventory.
        self.assertEqual(audit_log.read_text(), '{"event":"wifi_capture"}\n')
        # Ticket is one-use: replay fails closed back to a plan.
        replay = report.prune(self.base, self.ctx, {**clean, '_approval_ticket': token}, 'sess1')
        self.assertEqual(replay.get('approval_kind'), 'prune')
        self.assertEqual(self.audit[-1]['event'], 'wifi_prune')
        self.assertFalse(self.audit[-1]['dry_run'])

    def test_active_crack_job_shields_staged_evidence(self):
        self.seed()
        self.save_job('aaaaaa999999', state='running', tool='wifi_crack', updated=time.time())
        result = report.prune(self.base, self.ctx, {'action': 'status', 'older_than': 30}, 'sess1')
        self.assertTrue(result['crack_jobs_active'])
        kinds = {item['kind'] for item in result['items']}
        self.assertNotIn('evidence', kinds)

    def test_invalid_arguments(self):
        self.assertEqual(report.prune(self.base, self.ctx, {'action': 'wipe'}, 'sess1'),
                         {'status': 'invalid_arguments'})
        self.assertEqual(report.prune(self.base, self.ctx, {'action': 'status', 'older_than': 0}, 'sess1'),
                         {'status': 'invalid_arguments'})
        self.assertEqual(report.prune(self.base, self.ctx, {'action': 'status', 'older_than': 'x'}, 'sess1'),
                         {'status': 'invalid_arguments'})


if __name__ == '__main__':
    unittest.main()
