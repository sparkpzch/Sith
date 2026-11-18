"""All-six-phase offline journey through registry + native human callback + guard.

Only machine/transport boundaries are doubles. No handler, approval state, benchmark
rate parser, hash validator, persistence or staging implementation is replaced.
"""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from unittest import mock


class Driver:
    def __init__(self, verify, home):
        self.v, self.home = verify, home
        self.plugin = verify.load('optimization_plugin', verify.ROOT / 'plugins/aunda-parallels/__init__.py')
        self.guard = verify.load('optimization_guard', verify.ROOT / 'plugins/sith-guard/__init__.py')
        self.clarify = verify.native_clarify()
        self.ctx = verify.Context()
        self.settings = {'artifacts_dir': str(home / 'artifacts'), 'wifi_mac_helper': str(home / 'helper')}
        self.ctx.get_config = lambda key, default=None: self.settings.get(key, default)
        self.plugin.register(self.ctx)
        self.guard.register(self.ctx)
        self.counter = 0
        self.session = 'optimization'
        self.transport = Transport(self.plugin, home)

    def call(self, tool, args, answer=None, outcome='submitted', session=None, post_call=None, tamper=None):
        self.counter += 1
        call_id = 'optimization-' + str(self.counter)
        session = session or self.session
        before = self.guard.on_pre_tool_call(tool_name=tool, args=args, session_id=session, tool_call_id=call_id)
        if before and before['action'] == 'block':
            return {'blocked': True, 'error': before['message']}
        actual = before['args'] if before and before['action'] == 'modify' else args
        token = self.v.CALL_CONTEXT.set(call_id)
        try:
            if tool == 'clarify':
                result = self.clarify(actual['questions'], callback=lambda shown: {
                    'answers': {'q0': answer(shown) if callable(answer) else answer}, 'outcome': outcome})
            else:
                result = self.ctx.handlers[tool](actual, session_id=session)
        finally:
            self.v.CALL_CONTEXT.reset(token)
        if tamper:
            result = json.dumps(tamper(json.loads(result)))
        self.guard.on_post_tool_call(tool_name=tool, args=actual, result=result, session_id=session, tool_call_id=post_call or call_id)
        transformed = self.guard.on_transform_tool_result(tool_name=tool, args=actual, result=result, session_id=session, tool_call_id=call_id)
        return json.loads(transformed or result)

    def confirm(self, plan, accept=True, outcome='submitted'):
        answer = 'Confirm exact plan' if accept else 'Cancel'
        return self.call('clarify', {'questions': [{'question': plan['plan_id']}]}, answer, outcome)


class Transport:
    def __init__(self, plugin, home):
        self.p, self.home = plugin, home
        self.original_exec = plugin._crack_exec
        self.remote = home / 'remote'
        self.remote.mkdir()
        self.captures, self.cracks = {}, {}
        self.benchmarks, self.copies, self.signals = 0, 0, 0
        self.version, self.device, self.fail_bench, self.fail_id = 'vTEST-1', 'Synthetic device A', False, False
        self.owned, self.exit_after_signal, self.cleanup, self.unreachable = True, True, 'ok', False
        self.corrupt_copy, self.change_source = False, False

    def result(self, text='', code=0):
        return subprocess.CompletedProcess([], code, text, '')

    def cap_id(self, script):
        ids = re.findall(r'/tmp/aunda_wifi/([a-f0-9]{12})', script)
        assert ids, 'unrecognized capture operation'
        return ids[0]

    def ssh(self, ctx, script, timeout):
        if self.unreachable:
            return self.result('', 255)
        if script == 'echo __aunda_ok__':
            return self.result('__aunda_ok__')
        if 'AUNDA_CAP_EOF' in script:
            run = self.cap_id(script)
            self.captures[run] = 'capturing'
            (self.remote / (run + '.22000')).write_text(hash_fixture())
            return self.result('STARTED')
        if '__O_BEGIN__' in script:
            run = self.cap_id(script)
            state = self.captures[run]
            if state == 'capturing':
                return self.result('__O_BEGIN__\n__O_END__\nALIVE=yes\n')
            tail = 'ERROR=fixture_backend_failed\n' if state == 'failed' else ''
            tail += 'STOPPED=yes\n' if state == 'canceled' else ''
            return self.result('__O_BEGIN__\nSEEN=yes\nHANDSHAKE=yes\nHASH22000=yes\nCH=1\n' + tail +
                               'CLEANUP=' + self.cleanup + '\nRC=0\n__CAP_DONE__\n__O_END__\nALIVE=no\n')
        raise AssertionError('Unexpected SSH transport operation; real SSH prohibited')

    def execute(self, ctx, backend, script, timeout):
        if self.unreachable:
            return self.result('', 255)
        if '# WIFI_OWNED_CANCEL' in script:
            # Hardware/process boundary returns ownership result; production script must validate birth and command.
            assert 'lstart=' in script and 'EXPECTED' in script and 'COMMAND' in script and 'GROUP' in script
            if not self.owned:
                return self.result('OWNED=no', 1)
            self.signals += 1
            if self.exit_after_signal:
                if backend == 'vm':
                    self.captures[self.cap_id(script)] = 'canceled'
                else:
                    run = re.search(r'crack-([a-f0-9]{12})', script)[1]
                    self.cracks[run] = ('canceled', False)
            return self.result('OWNED=yes')
        if 'WIFI_BENCH_ID' in script:
            return self.result('' if self.fail_id else 'WIFI_BENCH_ID\n/fixture/hashcat\n' + self.version + '\nDEVICES\nDevice: ' + self.device + '\n', 1 if self.fail_id else 0)
        if ' -b -m 22000' in script:
            self.benchmarks += 1
            # Both per-device and aggregate lines: total must be 3000, never 6000.
            return self.result('Speed.#1.: 1.0 kH/s\nSpeed.#2.: 2.0 kH/s\nSpeed.#*.: 3.0 kH/s\n', 1 if self.fail_bench else 0)
        if "awk -F'[*]'" in script:
            # Execute the real generated validation/digest shell against local synthetic bytes.
            for remote in re.findall(r'/tmp/aunda_wifi/[a-f0-9]{12}\.22000', script):
                script = script.replace(remote, str(self.remote / Path(remote).name))
            script = script.replace('sha256sum', 'shasum -a 256')
            return self.original_exec(ctx, 'mac', script, timeout)
        if 'AUNDA_DRIVER_EOF' in script:
            run = re.search(r'crack-([a-f0-9]{12})', script)[1]
            self.cracks[run] = ('running', True)
            assert 'TB=1800' in script and 'PC=600' in script
            return self.result('STARTED')
        if 'LOGTAIL:' in script or '# WIFI_PROGRESS_READ' in script:
            run = re.search(r'crack-([a-f0-9]{12})', script)[1]
            state, alive = self.cracks[run]
            return self.result(f'STATE={state}\nPHASE=wordlist\nALIVE={"yes" if alive else "no"}\nSHOW:\nENDSHOW\nLOGTAIL:\nENDLOG\n')
        if 'WLN=' in script:
            return self.result('WLN=1000\nRULEN=10\n')
        raise AssertionError('Unexpected compute transport operation; real hashcat prohibited')

    def copy(self, ctx, remote, local, timeout=120):
        self.copies += 1
        source = self.remote / Path(remote).name
        shutil.copyfile(source, local)
        if self.corrupt_copy:
            Path(local).write_text(hash_fixture('b'))
        if self.change_source:
            source.write_text(hash_fixture('c'))
        return True, 'synthetic copy'


def hash_fixture(char='a'):
    return 'WPA*01*' + char * 32 + '*021122334455*026677889900*74657374***\n'


def run(verify):
    phases = {}
    with tempfile.TemporaryDirectory(prefix='sith-optimization-') as tmp:
        home = Path(tmp)
        # Native clarify imports from the actual installed home before all product paths are isolated.
        d = Driver(verify, home)
        p, t = d.plugin, d.transport
        native_source = (verify.FIXTURES / 'mac.json').read_text()
        helper = home / 'helper'
        helper.write_text('#!' + sys.executable + '\nprint(' + repr(native_source) + ')\n')
        helper.chmod(0o700)
        with mock.patch.dict(os.environ, {'HOME': str(home), 'AUNDA_PARALLELS_SSH': 'fixture@127.0.0.1'}), \
             mock.patch.object(p, '_ssh_exec', side_effect=t.ssh), \
             mock.patch.object(p, '_crack_exec', side_effect=t.execute), \
             mock.patch.object(p, '_scp_from_vm', side_effect=t.copy):
            # Phase 1: real native device choice -> scan -> all APs -> explicit scope confirmation.
            assert d.call('wifi_scan', {'device': 'mac'}).get('blocked')
            d.call('clarify', {'questions': [{'question': p._scan.QUESTION}]}, 'Mac')
            scan = d.call('wifi_scan', {'device': 'mac'})
            assert scan['count'] == 3 and all(not row['in_scope'] for row in scan['options'])
            assert scan['options'][0]['ssid'] == scan['options'][1]['ssid']
            assert scan['options'][2]['ssid_state'] == 'hidden'
            target = scan['options'][0]['bssid']
            chosen = d.call('clarify', {'questions': [{'question': 'เลือก AP'}]}, lambda shown: shown[0]['choices'][0])
            assert chosen['scope_authorized'] is False and chosen['scope_prefill']['target'] == target
            assert not p._wifi_scope_file().exists()
            for sid, scan_id in [('other', scan['run_id']), (d.session, 'forged')]:
                assert 'error' in d.call('wifi_scope', {'action': 'prefill', 'scan_id': scan_id, 'target': target}, session=sid)
            scope = d.call('wifi_scope', chosen['scope_prefill'])
            d.confirm(scope, accept=False)
            assert d.call('wifi_scope', scope['start_args']).get('blocked')
            # An actual native reply delivered under another call cannot approve scope.
            d.call('clarify', {'questions': [{'question': scope['plan_id']}]}, 'Confirm exact plan', post_call='forged-call')
            assert d.call('wifi_scope', scope['start_args']).get('blocked')
            with mock.patch.object(p._scan.time, 'monotonic', return_value=p._scan.time.monotonic() + 121):
                assert 'error' in d.call('wifi_scope', {'action': 'prefill', 'scan_id': scan['run_id'], 'target': target})
                assert d.call('wifi_scope', scope['start_args']).get('blocked')
            d.confirm(scope)
            added = d.call('wifi_scope', scope['start_args'])
            assert added['wifi_scope'] == [target]
            assert d.call('wifi_scope', {'action': 'status'})['wifi_scope'] == [target]
            assert p._wifi_scope_file().stat().st_mode & 0o777 == 0o600
            # Hidden and duplicate APs were native direct choices, with no truncation.
            assert len(chosen['responses'][0]['choices_offered']) == 3
            phases['scan_scope'] = 'pass: every AP available; forged/cross-session/canceled scope rejected; exact BSSID persisted'

            # Phase 2: unknown classifications cannot produce an executable capture plan.
            for security in ('unknown', 'mixed', 'sae_only', 'enterprise'):
                assert 'error' in d.call('wifi_capture', {'action': 'plan', 'bssid': target, 'security': security})
            cap = d.call('wifi_capture', {'action': 'plan', 'bssid': target, 'security': 'wpa2_psk', 'duration': 15, 'stage_backend': 'mac'})
            assert cap['recommendation']['method'] == 'handshake'
            assert 'pmkid_support' in cap['recommendation']['unknowns'] and not cap['recommendation']['capture_ready']
            assert d.call('wifi_capture', cap['start_args']).get('blocked')
            d.confirm(cap, outcome='cancelled')
            assert d.call('wifi_capture', cap['start_args']).get('blocked')
            d.confirm(cap)
            assert d.call('wifi_capture', {**cap['start_args'], 'duration': 600}).get('blocked')
            started = d.call('wifi_capture', cap['start_args'])
            assert started['state'] == 'capturing', started
            run_id = started['run_id']
            assert d.call('wifi_capture', cap['start_args']).get('blocked') or len(t.captures) == 1
            t.captures[run_id] = 'finished'
            captured = d.call('wifi_capture', {'action': 'status', 'run_id': run_id})
            assert captured['hash22000_ready'] and captured['cleanup'] == 'ok', captured
            assert captured['staging']['status'] == 'verified', captured
            remote = captured['capture_22000']
            staged = Path(captured['staging']['path'])
            assert staged.read_text() == hash_fixture() and staged.stat().st_mode & 0o777 == 0o400
            assert t.copies == 1
            phases['capture'] = 'pass: security unknowns preserved; canceled/changed/unconfirmed capture blocked; exact plan launched'

            # Phase 3 + 6: real hash validation/staging, measured-only cache and restart reuse.
            advice_args = {'action': 'advise', 'capture': remote, 'backend': 'mac', 'bssid': target}
            advice = d.call('wifi_crack', advice_args)
            assert advice['hashrate_hs'] == 3000 and advice['backend'] == 'mac', advice
            assert advice['start_args']['max_runtime'] == 1800 and advice['start_args']['phase_runtime'] == 600
            assert d.call('wifi_crack', advice_args)['hashrate_hs'] == 3000
            assert t.copies == 1 and t.benchmarks == 1
            # Fresh implementation modules/registry keep persisted records, never in-memory fake state.
            restarted = verify.load('optimization_restart', verify.ROOT / 'plugins/aunda-parallels/__init__.py')
            restart_ctx = verify.Context()
            restarted.register(restart_ctx)
            with mock.patch.object(restarted, '_ssh_exec', side_effect=t.ssh), \
                 mock.patch.object(restarted, '_crack_exec', side_effect=t.execute), \
                 mock.patch.object(restarted, '_scp_from_vm', side_effect=t.copy):
                again = json.loads(restart_ctx.handlers['wifi_crack'](advice_args, session_id=d.session))
                assert again['hashrate_hs'] == 3000 and t.copies == 1 and t.benchmarks == 1
            for change in ('version', 'device', 'options', 'expiry', 'future_timestamp'):
                if change == 'version':
                    t.version = 'vTEST-2'
                elif change == 'device':
                    t.device = 'Synthetic device B'
                elif change == 'options':
                    d.settings['mac_hashcat_opts'] = '--backend-ignore-opencl'
                else:
                    for path in (home / '.aunda/benchmarks').glob('*.json'):
                        row = json.loads(path.read_text())
                        row['measured_at'] = 0 if change == 'expiry' else __import__('time').time() + 120
                        path.write_text(json.dumps(row))
                before = t.benchmarks
                assert d.call('wifi_crack', advice_args)['hashrate_hs'] == 3000
                assert t.benchmarks == before + 1
            # Failure even with plausible speed text must not be cached or issue a ready plan.
            t.version, t.fail_bench = 'vFAIL', True
            failed = d.call('wifi_crack', advice_args)
            assert failed.get('backend_ready') is False and 'plan_id' not in failed
            t.fail_bench, t.fail_id = False, True
            assert d.call('wifi_crack', advice_args).get('backend_ready') is False
            t.fail_id, t.version = False, 'vTEST-2'
            assert all(path.stat().st_mode & 0o777 == 0o600 for path in (home / '.aunda/benchmarks').glob('*.json'))
            assert len(list((home / '.aunda/benchmarks').glob('*.json'))) <= p._bench.MAX_RECORDS
            # VM identity is obtained through that backend, never the Mac hardware probe.
            count = t.benchmarks
            vm_advice = d.call('wifi_crack', {**advice_args, 'backend': 'vm'})
            assert vm_advice['backend'] == 'vm' and vm_advice['hashrate_hs'] == 3000
            assert t.benchmarks == count + 1
            # Exercise the real configured disk bound through registered methods, not private setters.
            for index in range(p._bench.MAX_RECORDS + 2):
                t.version = 'vBOUND-' + str(index)
                assert d.call('wifi_crack', {'action': 'methods', 'backend': 'mac'})['hashrate_hs'] == 3000
            assert len(list((home / '.aunda/benchmarks').glob('*.json'))) == p._bench.MAX_RECORDS
            assert not any(json.loads(path.read_text())['identity']['version'] == 'vFAIL' for path in (home / '.aunda/benchmarks').glob('*.json'))
            t.version = 'vTEST-2'
            phases['benchmark'] = 'pass: aggregate=3000 fixture H/s; persisted reuse; device/version/options/TTL invalidation; failures issue no plan'

            # Phase 4: proposed facts are not remembered until native exact confirmation.
            hints = d.call('wifi_hints', {'action': 'propose', 'bssid': target, 'hints': {'length': 9, 'charset': ['lower', 'digit'], 'prefix': 'Ab'}})
            assert d.call('wifi_hints', {'action': 'read', 'bssid': target})['hints'] == {}
            assert 'error' in json.loads(d.ctx.handlers['wifi_hints'](hints['start_args'], session_id=d.session))
            d.confirm(hints, False)
            assert d.call('wifi_hints', hints['start_args']).get('blocked')
            d.confirm(hints)
            saved = d.call('wifi_hints', hints['start_args'])
            assert saved['status'] == 'saved' and saved['hints']['prefix'] == 'Ab'
            assert d.call('wifi_hints', hints['start_args']).get('blocked')
            assert json.loads(restart_ctx.handlers['wifi_hints']({'action': 'read', 'bssid': target}, session_id=d.session))['hints'] == saved['hints']
            other = scan['options'][1]['bssid']
            assert d.call('wifi_hints', {'action': 'read', 'bssid': other})['hints'] == {}
            revised = d.call('wifi_hints', {'action': 'propose', 'bssid': target, 'hints': {'length': 10}, 'clear': ['prefix']})
            assert revised['diff']['prefix']['new'] is None
            d.confirm(revised)
            assert d.call('wifi_hints', revised['start_args'])['hints'] == {'length': 10, 'charset': ['lower', 'digit']}
            for bad in ({'password': 'never'}, {'prefix': 'entirepassword'}, {'length': True}, {'charset': ['guessed']}):
                assert 'error' in d.call('wifi_hints', {'action': 'propose', 'bssid': target, 'hints': bad})
            hint_file = next((home / '.aunda/hints').glob('*.json'))
            row = json.loads(hint_file.read_text())
            assert row['provenance'] == {'approval': 'native_exact_plan', 'session': d.session}
            assert hint_file.stat().st_mode & 0o777 == 0o600
            original_record = hint_file.read_text()
            hint_file.write_text('{"schema":1,"provenance":"forged"}')
            assert d.call('wifi_hints', {'action': 'read', 'bssid': target})['hints'] == {}
            hint_file.write_text(original_record)
            advice = d.call('wifi_crack', advice_args)
            assert advice['remembered_hints']['length'] == 10 and advice['attack'] == 'mask'
            phases['hints'] = 'pass: native-confirmed schema/provenance; restart and target isolation; correction/clearing/diff; guessed/full-password fields rejected'

            # Real crack native confirmation, exact arguments, launch and actual parsed transport state.
            assert d.call('wifi_crack', {'action': 'start', **advice['start_args']}).get('blocked')
            menu = d.call('clarify', {'questions': [{'question': advice['plan_id']}]}, 'เริ่มตามแผนนี้')
            assert menu['outcome'] == 'submitted'
            t.version = 'changed-after-confirmation'
            failed_start = d.call('wifi_crack', {'action': 'start', **advice['start_args']})
            assert 'changed after advice' in failed_start['error'] and not t.cracks
            assert d.call('wifi_crack', {'action': 'start', **advice['start_args']}).get('blocked')
            t.version = 'vTEST-2'
            advice = d.call('wifi_crack', advice_args)
            d.call('clarify', {'questions': [{'question': advice['plan_id']}]}, 'เริ่มตามแผนนี้')
            crack = d.call('wifi_crack', {'action': 'start', **advice['start_args']})
            assert crack['state'] == 'running', crack
            crack_id = crack['run_id']
            assert d.call('wifi_crack', {'action': 'start', **advice['start_args']}).get('blocked')

            # Phase 5: read-only inventory, scoped explicit cancel, ownership and observed exit/cleanup.
            snapshot = {str(path): path.read_bytes() for path in home.rglob('*') if path.is_file()}
            signals = t.signals
            status = d.call('wifi_progress', {})
            assert status['read_only'] and any(r['run_id'] == crack_id and r['state'] == 'running' for r in status['jobs'])
            assert t.signals == signals
            assert snapshot == {str(path): path.read_bytes() for path in home.rglob('*') if path.is_file()}
            assert d.call('wifi_progress', {}, session='other')['jobs'] == []
            with mock.patch.object(restarted, '_crack_exec', side_effect=t.execute), mock.patch.object(restarted, '_ssh_exec', side_effect=t.ssh):
                restored_jobs = json.loads(restart_ctx.handlers['wifi_progress']({}, session_id=d.session))
                assert any(row['run_id'] == crack_id for row in restored_jobs['jobs'])
            t.cracks[crack_id] = ('budget_exhausted', False)
            assert any(row['state'] == 'budget_exhausted' for row in d.call('wifi_progress', {})['jobs'])
            t.cracks[crack_id] = ('running', True)
            t.unreachable = True
            assert any(r['state'] == 'unknown' for r in d.call('wifi_progress', {})['jobs'] if r['tool'] != 'wifi_scan')
            t.unreachable = False
            cancel = d.call('wifi_progress', {'action': 'cancel', 'run_id': crack_id})
            d.confirm(cancel, False)
            assert d.call('wifi_progress', cancel['start_args']).get('blocked')
            d.confirm(cancel)
            t.owned = False
            refused = d.call('wifi_progress', cancel['start_args'])
            assert refused['jobs'][0]['state'] == 'unknown' and t.signals == signals
            t.owned, t.exit_after_signal = True, False
            cancel = d.call('wifi_progress', {'action': 'cancel', 'run_id': crack_id})
            d.confirm(cancel)
            assert d.call('wifi_progress', cancel['start_args'])['jobs'][0]['state'] == 'cancel_requested'
            t.exit_after_signal = True
            cancel = d.call('wifi_progress', {'action': 'cancel', 'run_id': crack_id})
            d.confirm(cancel)
            stopped = d.call('wifi_progress', cancel['start_args'])['jobs'][0]
            assert stopped['state'] == 'canceled' and stopped['alive'] is False
            assert 'keys' not in json.dumps(status)
            # Capture cancellation observes restoration failure without claiming cleanup succeeded.
            cap = d.call('wifi_capture', {'action': 'plan', 'bssid': target, 'security': 'wpa2_psk'})
            d.confirm(cap)
            cap2 = d.call('wifi_capture', cap['start_args'])
            cancel = d.call('wifi_progress', {'action': 'cancel', 'run_id': cap2['run_id']})
            d.confirm(cancel)
            t.cleanup = 'failed'
            stopped = d.call('wifi_progress', cancel['start_args'])['jobs'][0]
            assert stopped['state'] == 'canceled' and stopped['cleanup'] == 'failed'
            t.cleanup = 'ok'
            t.captures[cap2['run_id']] = 'failed'
            assert d.call('wifi_capture', {'action': 'status', 'run_id': cap2['run_id']})['state'] == 'failed'
            phases['progress'] = 'pass: read-only state; explicit native cancellation; ownership refusal; pending/observed exit; cleanup failure and unreachable unknown preserved'

            # Repeated completion and start/advice must reuse the same verified copy after fresh modules.
            assert d.call('wifi_capture', {'action': 'status', 'run_id': run_id})['staging']['path'] == str(staged)
            assert t.copies == 1 and (t.remote / Path(remote).name).read_text() == hash_fixture()
            assert 'error' in d.call('wifi_crack', {**advice_args, 'bssid': other})
            # A fresh scan failure invalidates the previous scan snapshot and picker.
            helper.write_text('#!' + sys.executable + '\nprint(' + repr(json.dumps({'status': 'permission_denied', 'error': 'synthetic permission denial'})) + ')\n')
            d.call('clarify', {'questions': [{'question': p._scan.QUESTION}]}, 'Mac')
            assert d.call('wifi_scan', {'device': 'mac'})['status'] == 'permission_denied'
            assert 'error' in d.call('wifi_scope', {'action': 'prefill', 'scan_id': scan['run_id'], 'target': target})
            assert 'scope_prefill' not in d.call('clarify', {'questions': [{'question': 'เลือก AP'}]}, 'Other')
            staged.chmod(0o600)
            staged.write_text(hash_fixture('b'))
            assert 'error' in d.call('wifi_crack', advice_args)
            staged.write_text(hash_fixture())
            staged.chmod(0o400)
            # Local symlink evidence and remote-changing transfers are rejected by actual digest validation.
            symlink = home / 'alias.22000'
            symlink.symlink_to(staged)
            assert 'error' in d.call('wifi_crack', {**advice_args, 'capture': str(symlink), 'capture_is_local': True})
            fresh = 'f' * 12
            (t.remote / (fresh + '.22000')).write_text(hash_fixture('d'))
            t.corrupt_copy = True
            assert 'error' in d.call('wifi_crack', {**advice_args, 'capture': '/tmp/aunda_wifi/' + fresh + '.22000'})
            t.corrupt_copy, t.change_source = False, True
            assert 'error' in d.call('wifi_crack', {**advice_args, 'capture': '/tmp/aunda_wifi/' + fresh + '.22000'})
            t.change_source = False
            assert not list((home / '.aunda/evidence').glob('.transfer-*'))
            assert (t.remote / Path(remote).name).exists()
            # Destination symlinks are rejected without following or replacing them.
            source = t.remote / ('e' * 12 + '.22000')
            source.write_text(hash_fixture('e'))
            destination = home / '.aunda/evidence' / (hashlib.sha256(source.read_bytes()).hexdigest() + '.22000')
            destination.symlink_to(staged)
            assert 'error' in d.call('wifi_crack', {**advice_args, 'capture': '/tmp/aunda_wifi/' + source.name})
            assert destination.is_symlink() and source.exists()
            verify_cancel_shell(p, home)
            phases['evidence'] = 'pass: completion/advice/start/restart reuse; SHA source stability; corruption/symlink rejection; read-only copies; originals retained'
            audit = [json.loads(line) for line in (home / 'artifacts/audit.jsonl').read_text().splitlines()]
            assert any(r.get('event') == 'wifi_scope_add' for r in audit)
            assert any(r.get('event') == 'wifi_hints_confirmed' for r in audit)
            assert any(r.get('status') == 'cancel_requested' for r in audit)
    assert len(phases) == 6
    return {'status': 'pass', 'phases': phases, 'hardware': 'UNVERIFIED: synthetic transport/device/benchmark output only',
            'cleanup': 'temporary state removed; no services or real hardware commands started'}


def verify_cancel_shell(plugin, home):
    """Execute actual generated cancellation checks with fake ps/signal functions."""
    job = home / 'cancel-process-double'
    job.mkdir()
    (job / 'pgid').write_text('42424242')
    (job / 'identity').write_text('fixture birth')
    log = job / 'signals'
    for identity, command, pid, expected in [
        ('fixture birth', 'bash ' + str(job / 'driver.sh'), '42424242', True),
        ('stale birth', 'bash ' + str(job / 'driver.sh'), '42424242', False),
        ('fixture birth', 'bash unrelated-driver', '42424242', False),
        ('fixture birth', 'unrelated bash ' + str(job / 'driver.sh'), '42424242', False),
        ('fixture birth', 'bash ' + str(job / 'driver.sh'), '0', False),
        ('fixture birth', 'bash ' + str(job / 'driver.sh'), 'forged', False),
    ]:
        (job / 'pgid').write_text(pid)
        log.write_text('')
        prefix = ('ps(){ case "$*" in *lstart*) printf "%s\\n" ' + shlex.quote(identity) +
                  ';; *args*) printf "%s\\n" ' + shlex.quote(command) +
                  ';; *pgid*) echo 42424242;; esac; }\n' +
                  'kill(){ echo signal >> ' + shlex.quote(str(log)) + '; };\n' +
                  'pkill(){ echo child_signal >> ' + shlex.quote(str(log)) + '; };\n')
        result = subprocess.run(['bash', '-c', prefix + plugin._owned_cancel_script(str(job))], capture_output=True, text=True, timeout=5)
        assert bool(log.read_text()) is expected, (identity, command, pid, result.stdout, result.stderr)
        assert ('OWNED=yes' in result.stdout) is expected
