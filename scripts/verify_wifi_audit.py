#!/usr/bin/env python3
"""Offline entry-point check. Only transport/native-process hardware boundaries are replaced."""
import argparse
import contextvars
import ast
import hashlib
import shutil
import statistics
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'evals/fixtures/wifi_scan'
NATIVE_HOST = Path.home() / '.hermes/hermes-agent'
CALL_CONTEXT = contextvars.ContextVar('approval_tool_call_id', default='')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def native_clarify():
    host = NATIVE_HOST
    if not (host / 'tools/clarify_tool.py').is_file():
        raise RuntimeError('UNVERIFIED: installed Hermes clarify_tool source is missing')
    sys.path.insert(0, str(host))
    # Import the real host implementation, including normalization/result/callback handling.
    from tools.clarify_tool import clarify_tool
    # Do not invoke installed lifecycle observers: they can write outside the check sandbox.
    # Keep the actual human-input context manager and all clarify validation intact.
    import tools.human_input_hooks as human_hooks
    def offline_clarify(*args, **kwargs):
        with mock.patch.object(human_hooks, '_fire'):
            return clarify_tool(*args, **kwargs)
    return offline_clarify


class Context:
    def __init__(self):
        self.handlers = {}
        self.hooks = {}

    def get_config(self, key, default=None):
        return default

    def register_tool(self, name, handler, **kwargs):
        self.handlers[name] = handler

    def register_hook(self, name, handler):
        self.hooks[name] = handler


def select(guard, clarify, session, device, call='form', outcome='submitted'):
    before = guard.on_pre_tool_call(tool_name='clarify', args={'questions': [{'question': guard.wifi_scan_choice.QUESTION}]},
                                    session_id=session, tool_call_id=call)
    assert before['action'] == 'modify', before
    result = clarify(before['args']['questions'], callback=lambda shown: {'answers': {'q0': device}, 'outcome': outcome})
    guard.on_post_tool_call(tool_name='clarify', args=before['args'], result=result, session_id=session, tool_call_id=call)
    return json.loads(result)


def scan(ctx, guard, session, device, call='scan'):
    args = {'device': device}
    before = guard.on_pre_tool_call(tool_name='wifi_scan', args=args, session_id=session, tool_call_id=call)
    if before and before['action'] == 'block':
        return {'status': 'blocked', 'error': before['message']}
    if before:
        args = before['args']
    # Mirror the installed model_tools dispatcher: handler gets session, call ID is context-bound.
    token = CALL_CONTEXT.set(call)
    try:
        result = ctx.handlers['wifi_scan'](args, session_id=session)
    finally:
        CALL_CONTEXT.reset(token)
    guard.on_post_tool_call(tool_name='wifi_scan', args=args, result=result, session_id=session, tool_call_id=call)
    return json.loads(result)


def offline_baseline(plugin):
    """Same immutable synthetic input and two staging requests, before/after, nine rounds.

    Only file hashing/copying is measured. These numbers cannot predict radio or SSH speed.
    The baseline is frozen from the historical source revision recorded in the fixture.
    """
    frozen = (FIXTURES / 'staging_baseline.py').read_text()
    tree = ast.parse(frozen)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_verified_crack_input')
    provenance = {n.targets[0].id: ast.literal_eval(n.value) for n in tree.body
                  if isinstance(n, ast.Assign)}
    function_source = ast.get_source_segment(frozen, function) + '\n'
    assert hashlib.sha256(function_source.encode()).hexdigest() == provenance['FUNCTION_SHA256'], 'frozen baseline digest mismatch'
    before_times, after_times = [], []
    counts = {'before': [], 'after': []}
    for label in counts:
        for iteration in range(9):
            with tempfile.TemporaryDirectory(prefix='wifi-baseline-') as tmp:
                home = Path(tmp)
                source = home / 'synthetic.22000'
                source.write_text('WPA*01*' + 'a' * 32 + '*021122334455*026677889900*' + '74657374' + '***\n')
                copies = []
                def copy(ctx, remote, local, timeout=120):
                    shutil.copyfile(remote, local)
                    copies.append(source.stat().st_size)
                    return True, 'copied'
                def digest(ctx, backend, path):
                    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
                namespace = dict(Path=Path, uuid=__import__('uuid'), os=__import__('os'),
                                 _scp_from_vm=copy, _crack_input_digest=digest)
                exec(compile(ast.Module(body=[function], type_ignores=[]), '<frozen-staging-baseline>', 'exec'), namespace)
                method = namespace['_verified_crack_input'] if label == 'before' else plugin._verified_crack_input
                with mock.patch.object(plugin.Path, 'home', return_value=home), \
                     mock.patch.object(plugin, '_scp_from_vm', side_effect=copy), \
                     mock.patch.object(plugin, '_crack_input_digest', side_effect=digest):
                    started = time.perf_counter()
                    first = method(None, 'mac', str(source), False)
                    second = method(None, 'mac', str(source), False)
                    elapsed = time.perf_counter() - started
                assert first[1] == second[1] == digest(None, 'mac', str(source))
                counts[label].append(len(copies))
                (before_times if label == 'before' else after_times).append(elapsed)
    assert counts['before'] == [2] * 9 and counts['after'] == [1] * 9, counts
    def measured(values):
        return {'median_seconds': statistics.median(values), 'min_seconds': min(values), 'max_seconds': max(values)}
    return {'workload': 'two staging requests for the same synthetic hash file; local copy/digest transport double',
            'rounds_per_version': 9, 'baseline': {'source_revision': provenance['SOURCE_REVISION'],
                         'function_sha256': provenance['FUNCTION_SHA256'],
                         'fixture': 'evals/fixtures/wifi_scan/staging_baseline.py'},
            'before': {**measured(before_times), 'copies_per_round': 2},
            'after': {**measured(after_times), 'copies_per_round': 1},
            'limits': 'Local filesystem timings only. Added validation can cost more CPU; no radio, VM, SSH or GPU speed claim.'}


def run():
    plugin = load('verify_wifi_plugin', ROOT / 'plugins/aunda-parallels/__init__.py')
    guard = load('verify_wifi_guard', ROOT / 'plugins/sith-guard/__init__.py')
    clarify = native_clarify()
    ctx = Context()
    plugin.register(ctx)
    guard.register(ctx)
    assert 'wifi_scan' in ctx.handlers and 'pre_tool_call' in ctx.hooks
    evidence = []
    raw_mac = (FIXTURES / 'mac.json').read_text()
    csv = (FIXTURES / 'monitor.csv').read_text()
    vm = 'MODE=monitor\nCSV_BEGIN\n' + csv + '\nCSV_END\nSCAN_DONE=yes\nCLEANUP=ok\n'
    # Real handlers parse transport bytes/native JSON; never replace wifi_scan or its result.
    with tempfile.TemporaryDirectory(prefix='sith-wifi-smoke-') as tmp, \
         mock.patch.object(plugin.Path, 'home', return_value=Path(tmp)), \
         mock.patch.object(plugin, '_audit') as audit, \
         mock.patch.object(plugin, '_wifi_scope', return_value=set()), \
         mock.patch.object(plugin, '_ssh_exec', return_value=subprocess.CompletedProcess([], 0, vm, '')) as ssh:
        helper = Path(tmp) / 'fixture-helper'
        helper.write_text('fixture executable boundary')
        ctx.get_config = lambda key, default=None: str(helper) if key == 'wifi_mac_helper' else default
        with mock.patch.object(plugin.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, raw_mac, '')) as native:
            for device in ('mac', 'vm'):
                sid = 'offline-' + device
                assert scan(ctx, guard, sid, device)['status'] == 'blocked'
                assert json.loads(ctx.handlers['wifi_scan']({'device': device, '_scan_ticket': 'forged'}, session_id=sid))['status'] == 'choice_required'
                select(guard, clarify, sid, device.title() if device == 'mac' else 'VM')
                started = time.monotonic()
                result = scan(ctx, guard, sid, device)
                assert result['status'] == 'ok', result
                assert result['count'] == 3, result
                assert result['options'][0]['ssid'] == 'ทดสอบ, บ้าน'
                assert all(ap['device'] == device for ap in result['options'])
                assert scan(ctx, guard, sid, device)['status'] == 'blocked'
                evidence.append({'device': device, 'status': result['status'], 'count': result['count'], 'elapsed_seconds': time.monotonic() - started})
            assert ssh.call_count == 1 and native.call_count == 1
            select(guard, clarify, 'cancel', 'Mac', outcome='cancelled')
            assert scan(ctx, guard, 'cancel', 'mac')['status'] == 'blocked'
            select(guard, clarify, 'mismatch', 'Mac')
            assert scan(ctx, guard, 'mismatch', 'vm')['status'] == 'blocked'
            assert ssh.call_count == 1 and native.call_count == 1
            assert audit.call_count == 2
    baseline = offline_baseline(plugin)
    return {'offline_baseline': baseline, 'status': 'pass', 'scope': 'offline registered handlers + actual native clarify callback + guard hooks',
            'cases': evidence, 'hardware': 'UNVERIFIED: no radio/VM/hashcat execution or GUI rendering',
            'cleanup': 'isolated temporary directory removed; no services started'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--offline', action='store_true', required=True)
    parser.add_argument('--workflow-optimization', action='store_true')
    args = parser.parse_args()
    try:
        result = run()
        if args.workflow_optimization:
            import verify_wifi_optimization
            result['optimization'] = verify_wifi_optimization.run(sys.modules[__name__])
        print(json.dumps(result, ensure_ascii=False))
    except Exception as error:
        print(json.dumps({'status': 'fail', 'reason': type(error).__name__ + ': ' + str(error)}, ensure_ascii=False))
        sys.exit(1)
