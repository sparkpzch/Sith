"""Host-side plan/approval/transport for a rogue RADIUS (hostapd-wpe) credential test.

plan → read-only VM preflight + immutable plan; start → one human approval per plan (ask_once),
then the bounded runner on the VM; status/cancel/recover use run_id. Captured MSCHAPv2
challenge/response pairs are parsed out of the job-private hostapd-wpe.log and offered as
hashcat -m 5500 lines (`username::::response:challenge`, verified against hashcat 8.1.0).
No WPS PIN brute force, no credential portal, no auto-deauth, no automatic escalation.
"""
import base64
import hashlib
import json
import re
import shlex
import time
import uuid
from pathlib import Path

_plans = {}
PLAN_TTL = 900
# The hostapd-wpe log is job-private; only the bounded tail is read over SSH.
_LOG_TAIL_BYTES = 256 * 1024
# wpe/wpe-ng log block headers: "<type>: <ctime>". MSCHAPv2 blocks are `mschapv2` (outer) and
# `eap-ttls/mschapv2` (tunneled); `eap-ttls/mschap`/`eap-ttls/chap`/`eap-ttls/pap` are other
# methods and must not be mistaken for MSCHAPv2 (different challenge lengths / plaintext).
_HEADER = re.compile(r'^(eap-ttls/mschapv2|eap-ttls/mschap|eap-ttls/chap|eap-ttls/pap|mschapv2):\s')
_MSCHAPV2_TYPES = ('mschapv2', 'eap-ttls/mschapv2')
# 24-byte response, 8-byte challenge (both are fixed for MSCHAPv2).
_RESPONSE_LEN = 48
_CHALLENGE_LEN = 16


def _source():
    return Path(__file__).with_name('wifi_radius_runner.py').read_text()


def _remote(api, ctx, action, payload):
    if api.get('_ssh_target') and not api['_ssh_target'](ctx):
        raise RuntimeError('Cannot determine Kali VM IP; start the configured VM/Parallels Tools or configure its SSH target')
    source = base64.b64encode(_source().encode()).decode()
    boot = 'import base64;_SOURCE=base64.b64decode(' + repr(source) + ').decode();exec(compile(_SOURCE,"wifi_radius_runner","exec"))'
    argument = (base64.b64encode(json.dumps(payload).encode()).decode()
                if action in ('preflight', 'launch') else payload)
    cmd = 'sudo -n python3 -c ' + shlex.quote(boot) + ' ' + shlex.quote(action) + ' ' + shlex.quote(argument)
    proc = api['_ssh_exec'](ctx, cmd, 45 if action in ('launch', 'preflight') else 30)
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError):
        raise RuntimeError('VM radius runner unavailable; verify python3 and noninteractive sudo. No job state confirmed.')
    if not isinstance(data, dict):
        raise RuntimeError('Invalid VM radius response; check status before retrying')
    if proc.returncode and 'error' not in data:
        data['error'] = 'VM radius runner failed'
    return data


def _configuration(ctx, args):
    allowed = {'action', 'bssid', 'ssid', 'channel', 'duration', 'eap_user_file'}
    if set(args) - allowed:
        raise ValueError('Unknown plan fields: ' + ', '.join(sorted(set(args) - allowed)))
    return {
        'iface': ctx.get_config('radius_iface', default='') or ctx.get_config('wifi_iface', default='wlan0'),
        'bssid': (args.get('bssid') or '').lower(),
        'ssid': args.get('ssid', 'Aunda-RADIUS'),
        'channel': args.get('channel', 6),
        'duration': args.get('duration', 120),
        'eap_user_file': ctx.get_config('radius_eap_user_file', default='') or '',
    }


def parse_log(text):
    """Parse a hostapd-wpe log chunk into records.

    Block layout (both the original wpe and wpe-ng):
        <type>: <ctime>
        \t username:\t<name>
        \t challenge:\taa:bb:...        (8 bytes, colon-joined)
        \t response:\taa:bb:...         (24 bytes, colon-joined)
        \t jtr NETNTLM:\t\t<name>:$NETNTLM$<challenge>$<response>
        \t hashcat NETNTLM:\t<name>::::<response>:<challenge>   (wpe-ng only, ready -m 5500)
    The hashcat line has 6 colon-fields: username[:][:][domain][srvchall][response(48)][clichall(16)]
    — domain/srvchall are empty for wpe, so `user::::response:challenge` is what hashcat 8.1.0
    parses (module_05500.c: token 4 = 48 hex, token 5 = 16 hex, both FIXED_LENGTH).
    MSCHAPv2 records come from `mschapv2` / `eap-ttls/mschapv2` blocks (field-based, or the
    ready-made hashcat line when present). `eap-ttls/pap` blocks log a plaintext password and
    are reported separately (never as a hash); `eap-ttls/mschap`/`eap-ttls/chap` are other
    methods and are skipped. Returns (records, plaintexts)."""
    records, plaintexts = [], []
    seen = set()
    current, cur_type = {}, ''

    def flush():
        nonlocal current
        user, challenge, response = current.get('username'), current.get('challenge'), current.get('response')
        if (cur_type in _MSCHAPV2_TYPES and user and challenge and response
                and _valid(response, challenge)):
            key = (user.lower(), challenge, response)
            if key not in seen:
                seen.add(key)
                records.append({'username': user, 'response': response, 'challenge': challenge,
                                'hash_5500': f'{user}::::{response}:{challenge}'})
        current = {}

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = _HEADER.match(stripped)
        if m:
            flush()
            cur_type = m.group(1)
            continue
        if stripped.startswith('username:'):
            current['username'] = stripped.split(':', 1)[1].strip()
        elif stripped.startswith('challenge:'):
            current['challenge'] = _hex(stripped.split(':', 1)[1])
        elif stripped.startswith('response:'):
            current['response'] = _hex(stripped.split(':', 1)[1])
        elif stripped.startswith('hashcat NETNTLM:'):
            # wpe-ng ready-made -m 5500 line: username::::response:challenge = 6 colon fields
            # (user[:][:][domain][srvchall][response][clichall]; domain/srvchall empty for wpe).
            # hashcat 8.1.0's module_05500 parser requires exactly this shape, so the line is
            # handed over verbatim; tolerate a 5-field variant (user[:response][clichall]) too.
            flush()
            body = stripped.split(':', 1)[1].strip()
            parts = body.split(':')
            if len(parts) == 6:
                user, response, challenge = parts[0], parts[4], parts[5]
            elif len(parts) == 5:
                user, response, challenge = parts[0], parts[3], parts[4]
            else:
                continue
            user, response, challenge = (p.strip() for p in (user, response, challenge))
            key = (user.lower(), challenge, response)
            if key not in seen and _valid(response, challenge):
                seen.add(key)
                records.append({'username': user, 'response': response, 'challenge': challenge,
                                'hash_5500': body})
        elif stripped.startswith('password:'):
            # eap-ttls/pap block: plaintext password — reported, never hashed.
            user = current.get('username', '')   # capture before flush() clears the block
            flush()
            plaintexts.append({'username': user,
                               'password': stripped.split(':', 1)[1].strip()})
    flush()
    return records, plaintexts


def _hex(value):
    """'aa:bb:cc' → 'aabbcc' (both the jtr/challenge/response colon forms and plain hex pass)."""
    cleaned = value.strip().replace(':', '')
    return cleaned if re.fullmatch('[0-9a-fA-F]+', cleaned) else ''


def _valid(response, challenge):
    return (len(response) == _RESPONSE_LEN and len(challenge) == _CHALLENGE_LEN
            and re.fullmatch('[0-9a-fA-F]+', response) and re.fullmatch('[0-9a-fA-F]+', challenge))


def _to_hashcat(records):
    """Records → one `username::::response:challenge` line per unique pair (hashcat -m 5500)."""
    lines, seen = [], set()
    for r in records:
        if not _valid(r['response'], r['challenge']):
            continue
        key = (r['username'].lower(), r['response'], r['challenge'])
        if key in seen:
            continue
        seen.add(key)
        lines.append(r['hash_5500'])
    return lines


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
            api['_audit'](ctx, {'ts': time.time(), 'event': 'wifi_radius_' + action,
                               'run_id': rid, 'session': session_id, 'state': data.get('state'),
                               'cleanup': data.get('cleanup')})
            if data.get('state') in ('finished', 'canceled', 'failed', 'interrupted'):
                api['_save_artifact'](ctx, session_id, dict(data, run_id=rid, event='wifi_radius'))
            return json.dumps(data, ensure_ascii=False)
        if action == 'hashes':
            # Read-only: bounded tail of the job log, converted to hashcat -m 5500 lines.
            if set(args) - {'action', 'run_id'}:
                raise ValueError('hashes accepts only run_id')
            rid = args.get('run_id', '')
            if not re.fullmatch('[0-9a-f]{12}', rid):
                raise ValueError('Use the run_id returned by start')
            path = shlex.quote(f'/run/aunda-wifi-radius/{rid}/hostapd-wpe.log')
            proc = api['_ssh_exec'](ctx, f'cat {path} 2>/dev/null | tail -c ' + str(_LOG_TAIL_BYTES), 30)
            if proc.returncode and 'error' in (proc.stdout or ''):
                raise ValueError(proc.stdout)
            records, plaintexts = parse_log(proc.stdout or '')
            hashes = _to_hashcat(records)
            api['_audit'](ctx, {'ts': time.time(), 'event': 'wifi_radius_hashes',
                               'run_id': rid, 'session': session_id, 'count': len(hashes)})
            return json.dumps({'run_id': rid, 'count': len(hashes), 'hashes': hashes,
                               'plaintext': len(plaintexts) or None,
                               'hashcat': 'hashcat -m 5500 -a 0 <hashfile> <wordlist>',
                               'next': 'Write hashes to a file, then wifi_crack(action=\'start\', '
                                       'hash_family=\'mschapv2\', capture=<file>, backend=...) — or copy the lines '
                                       'out and crack offline.'}, ensure_ascii=False)
        if action == 'plan':
            c = _configuration(ctx, args)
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
                raise RuntimeError('Too many pending radius plans; let old plans expire')
            plan_id = uuid.uuid4().hex
            digest = hashlib.sha256(json.dumps(c, sort_keys=True).encode()).hexdigest()
            _plans[plan_id] = {'config': c, 'digest': digest, 'session': session_id, 'created': now}
            effects = [
                'Dedicated adapter temporarily becomes a rogue WPA2-Enterprise AP; reference AP is not modified.',
                'EAP identities and MSCHAPv2 challenge/response pairs are logged in the job-private '
                'hostapd-wpe.log and offered as hashcat -m 5500 lines; PEAP/TTLS tunneled EAP is logged, '
                'not decrypted.',
                'Only association and counter metadata are retained; TLS verification is not inferred.',
                'AP stops on budget expiry/service failure/cancel; failed cleanup is reported.',
                'A WPA3-Enterprise (EAP-pwd) client is a config-review result only — there is no offline '
                'EAP-pwd crack route here.',
            ]
            api['_audit'](ctx, {'ts': now, 'event': 'wifi_radius_plan', 'plan_id': plan_id,
                               'session': session_id, 'bssid': c['bssid'], 'digest': digest})
            return json.dumps({'plan_id': plan_id, 'config': c, 'preflight': ready,
                               'expires_in': PLAN_TTL, 'effects': effects,
                               'start_args': {'action': 'start', 'plan_id': plan_id},
                               'next': 'Show this exact plan and its effects to the operator. start requests '
                                       'one human approval for this plan.'}, ensure_ascii=False)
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
            description = ('Rogue RADIUS (hostapd-wpe) credential test: ' + json.dumps(c, ensure_ascii=False)
                           + '\nAdapter becomes a rogue WPA2-Enterprise AP; MSCHAPv2 challenge/response pairs '
                             'are logged and offered as hashcat -m 5500 lines. Bounded duration; restore '
                             'afterwards. No credential portal, no auto-deauth, no TLS bypass.')
            # Unique rule: global sudo auto-approve does not implicitly authorize a new radius plan.
            del _plans[plan_id]
            if not api['ask_once']('wifi_radius ' + plan_id, description,
                                   rule_key='wifi_radius_plan:' + uuid.uuid4().hex):
                api['_audit'](ctx, {'ts': time.time(), 'event': 'wifi_radius_denied', 'plan_id': plan_id,
                                   'session': session_id})
                return json.dumps({'denied': True, 'message': 'Plan not started; no automatic retry.'})
            ok, why = api['_wifi_authorized'](c['bssid'], '')
            if not ok:
                raise ValueError(why)
            rid = uuid.uuid4().hex[:12]
            api['_audit'](ctx, {'ts': time.time(), 'event': 'wifi_radius_start_requested',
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
            api['_save_artifact'](ctx, session_id, dict(data, event='wifi_radius'))
            return json.dumps(data, ensure_ascii=False)
        raise ValueError('action must be plan | start | status | cancel | recover | hashes')
    except Exception as exc:
        api['_audit'](ctx, {'ts': time.time(), 'event': 'wifi_radius_error', 'session': session_id,
                           'action': action, 'reason': str(exc)})
        return json.dumps({'error': str(exc)}, ensure_ascii=False)


SCHEMA = {
    'name': 'wifi_radius',
    'description': 'Rogue RADIUS credential test (hostapd-wpe) for authorized WPA2-Enterprise targets. plan performs read-only VM preflight and returns an immutable plan; show its effects, then start requests one human approval. The dedicated adapter becomes a rogue WPA2-Enterprise AP (WPA-EAP, PEAP/TTLS/MSCHAPv2) on a dedicated disconnected PHY; the reference AP is not modified. Captured MSCHAPv2 challenge/response pairs are logged in the job-private hostapd-wpe.log and offered as hashcat -m 5500 lines (`username::::response:challenge`) via action=hashes — crack them with wifi_crack(hash_family=\'mschapv2\') or offline. No credential portal, no DNS impersonation, no TLS bypass, no auto-deauth. A WPA3-Enterprise (EAP-pwd) client is a config-review result only. status/cancel/recover use run_id; cleanup does not need approval. The eap_user file is configured via radius_eap_user_file in the VM (mode 600), never from chat.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['plan', 'start', 'status', 'cancel', 'recover', 'hashes'], 'default': 'plan'},
        'bssid': {'type': 'string', 'description': 'Exact authorized reference AP BSSID; must already be in wifi_scope'},
        'ssid': {'type': 'string', 'default': 'Aunda-RADIUS', 'description': 'Rogue SSID to broadcast; 1–32 UTF-8 bytes'},
        'channel': {'type': 'integer', 'minimum': 1, 'maximum': 165, 'default': 6,
                    'description': '1–14 = 2.4 GHz; 36–165 = 5 GHz. DFS channels are rejected at VM preflight.'},
        'duration': {'type': 'integer', 'minimum': 15, 'maximum': 600, 'default': 120,
                     'description': 'Bounded AP lifetime in seconds (15–600); stops on expiry/cancel.'},
        'plan_id': {'type': 'string', 'description': 'From plan; only parameter accepted by start'},
        'run_id': {'type': 'string', 'description': 'From start; required by status/cancel/recover/hashes'},
    }, 'additionalProperties': False},
}