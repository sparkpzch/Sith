"""Host-side plan/approval/transport for a controlled lab AP and Internet relay."""
import base64
import hashlib
import importlib.util
import json
import re
import shlex
import time
import uuid
from pathlib import Path


_spec = importlib.util.spec_from_file_location('aunda_wifi_lab_runtime', Path(__file__).with_name('wifi_lab_runner.py'))
runtime = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runtime)
_plans = {}
PLAN_TTL = 900


def _source():
    return Path(__file__).with_name('wifi_lab_runner.py').read_text()


def _remote(api, ctx, action, payload):
    if api.get('_ssh_target') and not api['_ssh_target'](ctx):
        raise RuntimeError('Cannot determine Kali VM IP; start the configured VM/Parallels Tools or configure its SSH target')
    source = base64.b64encode(_source().encode()).decode()
    boot = 'import base64;_SOURCE=base64.b64decode(' + repr(source) + ').decode();exec(compile(_SOURCE,"wifi_lab_runner","exec"))'
    argument = (base64.b64encode(json.dumps(payload).encode()).decode()
                if action in ('preflight', 'launch') else payload)
    cmd = 'sudo -n python3 -c ' + shlex.quote(boot) + ' ' + shlex.quote(action) + ' ' + shlex.quote(argument)
    proc = api['_ssh_exec'](ctx, cmd, 45 if action in ('launch', 'preflight') else 30)
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError):
        raise RuntimeError('VM lab runner unavailable; verify python3 and noninteractive sudo. No job state confirmed.')
    if not isinstance(data, dict):
        raise RuntimeError('Invalid VM lab response; check status before retrying')
    if proc.returncode and 'error' not in data:
        data['error'] = 'VM lab runner failed'
    return data


def _configuration(ctx, args):
    allowed = {'action', 'mode', 'bssid', 'ssid', 'clients', 'channel', 'duration',
               'internet_access', 'security', 'downgrade_test'}
    if set(args) - allowed:
        raise ValueError('Unknown plan fields: ' + ', '.join(sorted(set(args) - allowed)))
    mode = args.get('mode', 'lab_ap')
    return runtime.validate({
        'iface': ctx.get_config('mitm_iface', default='') or ctx.get_config('wifi_iface', default='wlan0'),
        'mode': mode,
        'bssid': (args.get('bssid') or '').lower(),
        'ssid': args.get('ssid', 'Aunda-Lab') if mode == 'lab_ap' else args.get('ssid', ''),
        'clients': args.get('clients'),
        'channel': args.get('channel', 6),
        'duration': args.get('duration', 120),
        'internet_access': args.get('internet_access', False),
        'security': args.get('security', 'wpa2'),
        'downgrade_test': args.get('downgrade_test', False),
        'psk_file': ctx.get_config('mitm_psk_file', default='') or '',
    })


def handle(api, ctx, args, session_id=''):
    """Only an immutable, preflighted, same-session plan may launch a job."""
    action = args.get('action', 'plan')
    try:
        if action in ('status', 'cancel', 'recover'):
            if set(args) - {'action', 'run_id'}:
                raise ValueError('status/cancel/recover accept only run_id')
            rid = args.get('run_id', '')
            if not re.fullmatch('[0-9a-f]{12}', rid):
                raise ValueError('Use the run_id returned by start')
            data = _remote(api, ctx, action, rid)
            api['_audit'](ctx, {'ts': time.time(), 'event': 'wifi_mitm_' + action,
                               'run_id': rid, 'session': session_id, 'state': data.get('state'),
                               'cleanup': data.get('cleanup')})
            if data.get('state') in ('finished', 'canceled', 'failed', 'interrupted'):
                api['_save_artifact'](ctx, session_id, dict(data, run_id=rid, event='wifi_mitm'))
            return json.dumps(data, ensure_ascii=False)
        if action == 'plan':
            c = _configuration(ctx, args)
            # Lab AP cloning and client testing require the exact BSSID, not just a shared name.
            ok, why = api['_wifi_authorized'](c['bssid'], '')
            if not ok:
                raise ValueError(why)
            ready = _remote(api, ctx, 'preflight', c)
            if not ready.get('ready'):
                return json.dumps(dict(ready, plan_created=False), ensure_ascii=False)
            now = time.time()
            for key in list(_plans):
                if now - _plans[key]['created'] > PLAN_TTL:
                    del _plans[key]
            if len(_plans) >= 128:
                raise RuntimeError('Too many pending lab plans; let old plans expire')
            plan_id = uuid.uuid4().hex
            digest = hashlib.sha256(json.dumps(c, sort_keys=True).encode()).hexdigest()
            _plans[plan_id] = {'config': c, 'digest': digest, 'session': session_id, 'created': now}
            effects = [
                'Dedicated adapter temporarily becomes a test AP; reference AP is not modified.',
                'Only listed test-client MACs are accepted; MAC allowlists are not identity proof.',
                'Only association and byte/packet counters are retained; TLS verification is not inferred.',
                'AP stops on budget expiry/service failure/cancel; failed cleanup is reported.',
            ]
            if c['mode'] == 'evil_twin':
                effects.append('Broadcasts the supplied SSID; an existing client may reject its security/key. No automatic deauth.')
            if c['security'] == 'sae':
                effects.append('WPA3-Personal lab: SAE key management + mandatory PMF. SAE passwords are read from the configured '
                               'mitm_psk_file in the VM (password[|mac=<MAC>][|id=<identifier>] lines, mode 600), never from chat. '
                               'A WPA3-SAE client that fails to associate is a result, not an error; there is no offline SAE crack route.')
            if c.get('downgrade_test'):
                effects.append('Downgrade test: the reference SSID is re-broadcast with the selected weaker security (wpa2/open). '
                               'Authorized test clients that accept the downgrade will associate; a WPA3-only client may simply '
                               'fail to connect — that is the expected pass signal, not an error. Association/counter observation only.')
            if c['internet_access']:
                effects.append('Relays authorized client traffic to public Internet using the VM uplink; private IPv4 destinations are blocked.')
            else:
                effects.append('Isolated AP only: no Internet relay. Enable internet_access in a new plan to test traffic forwarding.')
            api['_audit'](ctx, {'ts': now, 'event': 'wifi_mitm_plan', 'plan_id': plan_id,
                               'session': session_id, 'bssid': c['bssid'], 'digest': digest})
            return json.dumps({'plan_id': plan_id, 'config': c, 'preflight': ready,
                               'expires_in': PLAN_TTL, 'effects': effects,
                               'start_args': {'action': 'start', 'plan_id': plan_id},
                               'next': 'Show this exact plan and its effects to the operator. start requests one human approval for this plan.'}, ensure_ascii=False)
        if action == 'start':
            if set(args) - {'action', 'plan_id'}:
                raise ValueError('start accepts only the immutable plan_id; make a new plan to change parameters')
            plan_id = args.get('plan_id', '')
            plan = _plans.get(plan_id)
            if not plan or plan['session'] != session_id or time.time() - plan['created'] > PLAN_TTL:
                raise ValueError('Missing, expired or other-session plan; request a new plan')
            c = plan['config']
            ok, why = api['_wifi_authorized'](c['bssid'], '')
            if not ok:
                raise ValueError(why)
            description = ('Controlled Wi-Fi ' + c['mode'] + ': ' + json.dumps(c, ensure_ascii=False)
                           + '\nAdapter becomes a test AP; only listed clients; Internet relay='
                           + str(c['internet_access']) + '; bounded duration; restore afterwards. No deauth or TLS bypass.')
            # Unique rule: global sudo auto-approve does not implicitly authorize a new lab plan.
            # Consume before prompting so concurrent/repeated starts cannot replay approval.
            del _plans[plan_id]
            if not api['ask_once']('wifi_mitm ' + plan_id, description,
                                   rule_key='wifi_mitm_plan:' + uuid.uuid4().hex):
                api['_audit'](ctx, {'ts': time.time(), 'event': 'wifi_mitm_denied', 'plan_id': plan_id,
                                   'session': session_id})
                return json.dumps({'denied': True, 'message': 'Plan not started; no automatic retry.'})
            ok, why = api['_wifi_authorized'](c['bssid'], '')
            if not ok:
                raise ValueError(why)
            rid = uuid.uuid4().hex[:12]
            api['_audit'](ctx, {'ts': time.time(), 'event': 'wifi_mitm_start_requested',
                               'run_id': rid, 'plan_id': plan_id, 'session': session_id,
                               'bssid': c['bssid'], 'digest': plan['digest']})
            try:
                data = _remote(api, ctx, 'launch', dict(c, run_id=rid))
            except Exception:
                return json.dumps({'run_id': rid, 'state': 'launch_unknown', 'cleanup': 'unknown',
                                   'error': 'Launch response lost. Use status/cancel with this run_id; do not retry start.'})
            if data.get('ready') is False:
                data.update(state='not_started', cleanup='not_needed')
            data.update(run_id=rid, plan_id=plan_id, runs_on=api['_runs_on'](ctx, 'vm'))
            api['_save_artifact'](ctx, session_id, dict(data, event='wifi_mitm'))
            return json.dumps(data, ensure_ascii=False)
        raise ValueError('action must be plan | start | status | cancel | recover')
    except Exception as exc:
        api['_audit'](ctx, {'ts': time.time(), 'event': 'wifi_mitm_error', 'session': session_id,
                           'action': action, 'reason': str(exc)})
        return json.dumps({'error': str(exc)}, ensure_ascii=False)


SCHEMA = {
    'name': 'wifi_mitm',
    'description': 'Controlled Wi-Fi lab AP/Evil Twin and optional Internet relay for authorized test clients. plan performs read-only VM preflight and returns an immutable plan; show its effects, then start requests one human approval. No deauth, credential portal, DNS impersonation or TLS bypass. Defaults: WPA2, isolated AP, 120s. Keys stay in configured mitm_psk_file in the VM. 2.4 GHz (1–14) and 5 GHz (36–165) channels; security open|wpa2|sae (sae = WPA3-Personal lab, hostapd >= 2.7). downgrade_test re-broadcasts a reference SSID with weaker security (evil_twin only) to observe client downgrade behavior. AP mode/dedicated disconnected PHY required. status/cancel/recover use run_id; cleanup does not need approval. A connection/counter is not proof of decrypted traffic or TLS failure.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['plan', 'start', 'status', 'cancel', 'recover'], 'default': 'plan'},
        'mode': {'type': 'string', 'enum': ['lab_ap', 'evil_twin'], 'default': 'lab_ap'},
        'bssid': {'type': 'string', 'description': 'Exact authorized reference AP BSSID; must already be in wifi_scope'},
        'ssid': {'type': 'string', 'description': 'Lab SSID or explicitly supplied reference SSID for evil_twin; 1–32 UTF-8 bytes'},
        'clients': {'type': 'array', 'minItems': 1, 'maxItems': 16, 'items': {'type': 'string'}, 'description': 'MACs of authorized test devices; account for per-network randomized MACs'},
        'channel': {'type': 'integer', 'minimum': 1, 'maximum': 165, 'default': 6,
                    'description': '1–14 = 2.4 GHz; 36–165 = 5 GHz. DFS 5 GHz channels are rejected at VM preflight (radar detection); use 36–48 or 149–165.'},
        'duration': {'type': 'integer', 'minimum': 15, 'maximum': 600, 'default': 120},
        'security': {'type': 'string', 'enum': ['wpa2', 'open', 'sae'], 'default': 'wpa2',
                     'description': 'sae = WPA3-Personal lab (SAE + mandatory PMF); passwords from the VM mitm_psk_file. Open is an explicit test choice, never an automatic fallback.'},
        'downgrade_test': {'type': 'boolean', 'default': False,
                           'description': 'evil_twin only: re-broadcast the reference SSID with wpa2/open to observe whether authorized clients accept the downgrade. A WPA3-only client failing to connect is the expected pass signal. Requires the reference ssid and a scope-listed bssid.'},
        'internet_access': {'type': 'boolean', 'default': False, 'description': 'Explicitly relay test-client traffic to the public Internet; requires slirp4netns'},
        'plan_id': {'type': 'string', 'description': 'From plan; only parameter accepted by start'},
        'run_id': {'type': 'string', 'description': 'From start; required by status/cancel/recover'},
    }, 'additionalProperties': False},
}
