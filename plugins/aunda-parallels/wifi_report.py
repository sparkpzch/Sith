"""Readiness preflight, saved-evidence report and bounded local evidence prune.

Read-only except wifi_prune(action='prune', dry_run=False), which deletes age-expired LOCAL
evidence only after an exact native-confirmed plan. Scope, keys, audit trail, hints, reports,
radio locks and non-terminal jobs are never touched. No radio or VM state is changed here;
the optional VM probe is read-only (interface/tool/sudo/disk inventory)."""
import json
import os
import re
import shutil
import time
from pathlib import Path

_RUN_ID = re.compile(r'[0-9a-f]{6,32}')
_BSSID = re.compile(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}')
# Job/artifact states that mean a process may still own the run; prune never touches them.
_NON_TERMINAL = ('scanning', 'capturing', 'running', 'cancel_requested', 'pending', 'unknown')
_MAX_RECORD_BYTES = 1024 * 1024
_MAX_LISTED = 200
_AUDIT_SCAN_LIMIT = 5000

SCHEMA_PREFLIGHT = {
    'name': 'wifi_preflight',
    'description': 'Read-only readiness check before a Wi-Fi audit pass: scope allowlist, target authorization, external-data mode, state directories, Mac hashcat/wordlist/rule and (depth=full) a read-only Kali VM probe (SSH, interface, capture tools, sudo, disk). No scan, no radio change, no approval needed. Audited.',
    'parameters': {'type': 'object', 'properties': {
        'target': {'type': 'string', 'description': 'Optional BSSID or ESSID to check against wifi-scope'},
        'depth': {'type': 'string', 'enum': ['local', 'full'], 'default': 'local',
                  'description': 'local = Mac-side checks only; full = also probe the configured Kali VM read-only over SSH'},
    }, 'additionalProperties': False},
}

SCHEMA_REPORT = {
    'name': 'wifi_report',
    'description': 'Build an engagement report from saved LOCAL evidence (artifact records, job rows, capture metadata, audit counts). Read-only: no radio, no VM, no file-content revalidation. Returns markdown or JSON and saves a copy under ~/.aunda/reports. Operator-supplied findings are included verbatim and labeled operator_reported; measured and reported facts are never mixed. Audited.',
    'parameters': {'type': 'object', 'properties': {
        'format': {'type': 'string', 'enum': ['markdown', 'json'], 'default': 'markdown'},
        'title': {'type': 'string', 'maxLength': 120, 'description': 'Short report title'},
        'findings': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 20,
                     'description': 'Operator-reported findings; stored verbatim under operator_reported'},
        'include_handshake': {'type': 'boolean', 'default': False,
                              'description': 'Include per-run handshake/PMKID evidence details (method, paths, state)'},
        'run_id': {'type': 'string', 'description': 'Restrict to one run_id'},
        'bssid': {'type': 'string', 'description': 'Restrict to one BSSID'},
        'session': {'type': 'string', 'description': 'Restrict to one saved session (default: all sessions)'},
    }, 'additionalProperties': False},
}

SCHEMA_PRUNE = {
    'name': 'wifi_prune',
    'description': 'Inventory and bounded cleanup of expired LOCAL evidence: capture metadata (~/.aunda/cap-*.json), artifact records, job rows, staged evidence and Mac crack directories older than `older_than` days. action=status (default) and dry_run=true are read-only; real deletion needs an exact native-confirmed plan. Never touches wifi-scope, keys, vm-ip, radio locks, hints, reports, audit.jsonl, or runs with non-terminal jobs. VM /tmp captures are noted, not pruned. Audited.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['status', 'prune'], 'default': 'status'},
        'older_than': {'type': 'integer', 'minimum': 1, 'maximum': 3650, 'default': 30,
                       'description': 'Age in days; only records older than this are listed or deleted'},
        'dry_run': {'type': 'boolean', 'default': True,
                    'description': "prune with dry_run=true previews the exact deletion set without deleting"},
        'plan_id': {'type': 'string'},
    }, 'additionalProperties': False},
}


# ---- shared helpers -------------------------------------------------------------------------

def _artifact_root(base, ctx):
    return Path(base['_artifacts_base'](ctx))


def _artifact_rows(base, ctx, session=None):
    """Readable artifact records: [{'session','run_id','row','path','mtime'}]. Symlinks outside
    the evidence root, oversized files and malformed JSON are skipped, never followed."""
    root = _artifact_root(base, ctx).resolve()
    rows = []
    try:
        for path in sorted(root.glob('*/*.json')):
            try:
                if not path.resolve().is_relative_to(root):
                    continue
                if path.stat().st_size > _MAX_RECORD_BYTES:
                    continue
                row = json.loads(path.read_text())
                if not isinstance(row, dict):
                    continue
                run_id = str(row.get('run_id') or '')
                if not _RUN_ID.fullmatch(run_id):
                    continue
                sess = path.parent.name
                if session and sess != session:
                    continue
                mtime = path.stat().st_mtime
                rows.append({'session': sess, 'run_id': run_id, 'row': row, 'path': path, 'mtime': mtime})
            except (OSError, ValueError, TypeError):
                continue
    except OSError:
        pass
    return rows


def _job_rows(base, session=None):
    """{run_id: job row} from the private jobs directory (schema 1, valid run_id)."""
    state = base['_state']
    out = {}
    try:
        for path in sorted(state.directory('jobs').glob('*.json')):
            row = state.read(path)
            if (row and row.get('schema') == 1 and _RUN_ID.fullmatch(str(row.get('run_id', '')))
                    and (not session or row.get('session') == session)):
                out[str(row['run_id'])] = row
    except (OSError, ValueError):
        pass
    return out


def _protected_runs(base, ctx):
    """Run ids that prune must never delete: non-terminal or cancel-requested jobs, and
    non-terminal artifact states (stale trackers still may own a process)."""
    jobs = _job_rows(base)
    prot = set()
    for run_id, row in jobs.items():
        if row.get('cancel_requested') or str(row.get('state', '')) in _NON_TERMINAL:
            prot.add(run_id)
    for item in _artifact_rows(base, ctx):
        if str(item['row'].get('state', '')) in _NON_TERMINAL:
            prot.add(item['run_id'])
    return prot


def _file_size(path):
    try:
        return path.lstat().st_size
    except OSError:
        return 0


def _dir_size(path, limit=4096):
    total, seen = 0, 0
    try:
        for parent, _dirs, files in os.walk(path):
            for name in files:
                seen += 1
                if seen > limit:
                    return total
                total += _file_size(Path(parent) / name)
    except OSError:
        pass
    return total


def _age_days(mtime, now):
    return max(0.0, round((now - mtime) / 86400.0, 1))


def _num(value):
    try:
        number = float(value)
        return number if number == number and number not in (float('inf'), float('-inf')) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _human_bytes(count):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if count < 1024 or unit == 'GB':
            return f"{count:.0f}{unit}" if unit == 'B' else f"{count:.1f}{unit}"
        count /= 1024.0
    return f"{count:.1f}GB"


# ---- preflight -------------------------------------------------------------------------------

def preflight(base, ctx, args, session):
    depth = args.get('depth') or 'local'
    if depth not in ('local', 'full'):
        return {'status': 'invalid_arguments'}
    checks = []

    def add(name, status, detail):
        checks.append({'check': name, 'status': status, 'detail': str(detail)[:300]})

    # 1. Scope allowlist — the fail-closed authorization anchor of every radio tool.
    try:
        scope = base['_wifi_scope']()
    except Exception:
        scope = set()
    if not scope:
        add('scope', 'fail', 'wifi-scope is EMPTY — no target is authorized; wifi_scope(action=add) needs human approval')
    else:
        add('scope', 'ok', f'{len(scope)} authorized target(s) in wifi-scope')
    target = str(args.get('target') or '').strip()
    if target:
        bssid = target if base['_is_bssid'](target) else ''
        ok, why = base['_wifi_authorized'](bssid, '' if bssid else target)
        add('target_authorization', 'ok' if ok else 'fail', why)

    # 2. External-data mode (wifi_locate and any outbound lookup).
    mode = base['_external_mode'](ctx)
    add('external_data', 'ok' if mode != 'off' else 'warn',
        f"external-data mode '{mode}'" + ('' if mode != 'off' else " — wifi_locate refuses while 'off'"))

    # 3. Private state directories (must be real dirs, never symlinks).
    state = base['_state']
    for name in ('jobs', 'evidence', 'hints', 'crack', 'reports'):
        try:
            path = state.directory(name)
            add('state_dir_' + name, 'ok' if path.is_dir() else 'warn',
                str(path) + ('' if path.is_dir() else ' (not created yet)'))
        except ValueError as exc:
            add('state_dir_' + name, 'fail', str(exc))

    # 4. Mac crack backend: hashcat binary + default wordlist/rule.
    bin_, _opts = base['_mac_hashcat'](ctx)
    resolved = bin_ if (bin_.startswith('/') and Path(bin_).is_file()) else shutil.which(bin_)
    add('mac_hashcat', 'ok' if resolved else 'warn',
        resolved or f"'{bin_}' not found — wifi_crack backend='mac' unavailable (backend='vm' still possible)")
    cfg_wl = (ctx.get_config('mac_wordlist', default='~/wordlists/rockyou.txt') or '~/wordlists/rockyou.txt')
    cfg_rule = (ctx.get_config('mac_rule', default='/opt/homebrew/share/hashcat/rules/best64.rule')
               or '/opt/homebrew/share/hashcat/rules/best64.rule')
    wl = Path(str(cfg_wl).strip()).expanduser()
    rule = Path(str(cfg_rule).strip()).expanduser()
    add('mac_wordlist', 'ok' if wl.is_file() else 'warn', str(wl) + ('' if wl.is_file() else ' (missing)'))
    add('mac_rule', 'ok' if rule.is_file() else 'warn', str(rule) + ('' if rule.is_file() else ' (missing)'))

    # 5. Optional read-only VM probe (depth=full): SSH, interface, tools, sudo, disk.
    vm_ok = None
    if depth == 'full':
        vm_ok, detail = base['_vm_reachable'](ctx)
        add('vm_ssh', 'ok' if vm_ok else 'fail', detail)
        if vm_ok:
            iface = str(ctx.get_config('wifi_iface', default='wlan0') or 'wlan0')
            script = ('echo "IFACE_CHECK:"\niw dev 2>/dev/null | awk \'/^[0-9a-z]/ {print $2}\'\n'
                      'for t in hcxdumptool hcxpcapngtool hashcat aircrack-ng; do\n'
                      '  command -v "$t" >/dev/null 2>&1 && echo "TOOL=$t:yes" || echo "TOOL=$t:no"\n'
                      'done\n'
                      'sudo -n true >/dev/null 2>&1 && echo "SUDO=passwordless" || echo "SUDO=needs_password"\n'
                      'df -kP /tmp 2>/dev/null | awk \'NR==2 {print "FREE_KB=" $4}\'\n')
            try:
                proc = base['_ssh_exec'](ctx, script, 30)
                out = proc.stdout or ''
                ifaces = {line.strip() for line in out.split('IFACE_CHECK:', 1)[-1].splitlines()
                          if line.strip() and '=' not in line and ':' not in line}
                add('vm_iface', 'ok' if iface in ifaces else 'warn',
                    f'{iface} present' if iface in ifaces else
                    f'{iface} not listed by `iw dev` (interfaces: {", ".join(sorted(ifaces)[:6]) or "none"})')
                tools = dict(re.findall(r'^TOOL=([a-z0-9_-]+):(yes|no)$', out, re.M))
                missing = [t for t, v in tools.items() if v == 'no']
                add('vm_tools', 'ok' if not missing else 'warn',
                    'hcxdumptool/hcxpcapngtool/hashcat/aircrack-ng present' if not missing
                    else 'missing in VM: ' + ', '.join(missing))
                sudo = 'SUDO=passwordless' in out
                add('vm_sudo', 'ok' if sudo else 'warn',
                    'passwordless sudo available' if sudo else 'sudo needs a password (hidden prompt flow at run time)')
                free = re.search(r'^FREE_KB=(\d+)$', out, re.M)
                if free:
                    kb = int(free.group(1))
                    add('vm_disk', 'ok' if kb >= 524288 else 'warn',
                        f'/tmp free {kb // 1024} MB' + ('' if kb >= 524288 else ' — low for captures'))
            except Exception as exc:
                add('vm_probe', 'warn', f'VM probe incomplete: {type(exc).__name__}')
            vm_ok = True

    failed = any(c['status'] == 'fail' for c in checks)
    warned = any(c['status'] == 'warn' for c in checks)
    scope_ok = any(c['check'] == 'scope' and c['status'] == 'ok' for c in checks)
    target_ok = all(c['status'] == 'ok' for c in checks if c['check'] == 'target_authorization')
    ready_for = {
        'scope_authorized': scope_ok and target_ok,
        'vm_backend': 'unknown (depth=local)' if vm_ok is None else ('ready' if vm_ok else 'not_ready'),
        'mac_crack': bool(resolved and wl.is_file()),
        'radio_jobs': 'ready' if scope_ok and not failed else ('unknown' if scope_ok else 'not_ready'),
    }
    base['_audit'](ctx, {'ts': time.time(), 'session': session, 'event': 'wifi_preflight',
                         'depth': depth, 'target': target[:64],
                         'status': 'not_ready' if failed else 'ready_with_warnings' if warned else 'ready'})
    return {'status': 'not_ready' if failed else 'ready_with_warnings' if warned else 'ready',
            'read_only': True, 'checks': checks, 'ready_for': ready_for,
            'limits': 'Saved-config and read-only probes only; adapter/radio state and live tool behavior are re-verified by each job. No scan or capture was started.'}


# ---- report ----------------------------------------------------------------------------------

def _audit_summary(base, ctx):
    path = _artifact_root(base, ctx) / 'audit.jsonl'
    counts, lines = {}, 0
    try:
        with path.open() as handle:
            for line in handle:
                lines += 1
                if lines > _AUDIT_SCAN_LIMIT:
                    break
                try:
                    event = json.loads(line).get('event')
                    if event:
                        counts[str(event)] = counts.get(str(event), 0) + 1
                except (ValueError, TypeError):
                    continue
    except OSError:
        pass
    return {'events': counts, 'lines': lines, 'truncated': lines > _AUDIT_SCAN_LIMIT}


def _collect_runs(base, ctx, args):
    run_filter = str(args.get('run_id') or '').strip().lower()
    bssid_filter = str(args.get('bssid') or '').strip().lower()
    if bssid_filter and not _BSSID.fullmatch(bssid_filter):
        bssid_filter = ''
    session_filter = str(args.get('session') or '').strip()
    jobs = _job_rows(base, session_filter or None)
    runs = {}
    for item in _artifact_rows(base, ctx, session_filter or None):
        row = item['row']
        run_id = item['run_id']
        if run_filter and run_id != run_filter:
            continue
        if bssid_filter and str(row.get('bssid') or '').lower() != bssid_filter:
            continue
        job = jobs.get(run_id) or {}
        state = job.get('state') or row.get('state') or 'unknown'
        entry = {
            'run_id': run_id, 'session': item['session'],
            'kind': str(row.get('event') or job.get('tool') or 'unknown'),
            'bssid': row.get('bssid') or job.get('bssid'), 'essid': row.get('essid'),
            'method': row.get('method'), 'channel': row.get('channel'),
            'state': str(state), 'cleanup': row.get('cleanup', job.get('cleanup')),
            'hash22000_ready': row.get('hash22000_ready'),
            'handshake_captured': row.get('handshake_captured'),
            'pmkid_captured': row.get('pmkid_captured'),
            'deauth': row.get('deauth'), 'error': str(row.get('error') or '')[:120] or None,
            'updated': max(_num(row.get('ts')), _num(job.get('updated_at')), item['mtime']),
        }
        if row.get('capture_22000'):
            entry['capture_22000'] = row['capture_22000']
        if row.get('capture_pcapng'):
            entry['capture_pcapng'] = row['capture_pcapng']
        runs[run_id] = entry
    # Job-only rows (e.g. scans) that have no artifact record still belong in the report.
    for run_id, job in jobs.items():
        if run_filter and run_id != run_filter:
            continue
        if run_id in runs:
            continue
        if bssid_filter and str(job.get('bssid') or '').lower() != bssid_filter:
            continue
        runs[run_id] = {'run_id': run_id, 'session': job.get('session'),
                        'kind': str(job.get('tool') or 'unknown'), 'bssid': job.get('bssid'),
                        'essid': None, 'method': None, 'channel': None,
                        'state': str(job.get('state') or 'unknown'), 'cleanup': job.get('cleanup'),
                        'hash22000_ready': None, 'handshake_captured': None, 'pmkid_captured': None,
                        'deauth': None, 'error': None,
                        'updated': _num(job.get('updated_at'))}
    if run_filter and run_filter not in runs:
        return None  # exact filter matched nothing
    return sorted(runs.values(), key=lambda r: (r['updated'], r['run_id']))


def _markdown_report(title, now, runs, handshake, findings, audit, scope_count):
    def esc(value):
        return str(value if value is not None else '-').replace('|', '\\|').replace('\n', ' ')[:60]

    def day(ts):
        return time.strftime('%Y-%m-%d', time.localtime(ts)) if ts else '-'

    lines = [f"# {title or 'Wi-Fi audit report'}", '']
    lines += [f"- Generated: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}",
              f"- Runs listed: {len(runs)} (saved local evidence only)",
              f"- Scope allowlist: {scope_count} authorized target(s)", '']
    by_kind, by_state = {}, {}
    for run in runs:
        by_kind[run['kind']] = by_kind.get(run['kind'], 0) + 1
        by_state[run['state']] = by_state.get(run['state'], 0) + 1
    lines += ['## Summary', '',
              '- By kind: ' + (', '.join(f'{k}={v}' for k, v in sorted(by_kind.items())) or 'none'),
              '- By state: ' + (', '.join(f'{k}={v}' for k, v in sorted(by_state.items())) or 'none'),
              f"- Audit events: {audit['lines']}" + (' (scan truncated)' if audit['truncated'] else ''), '']
    lines += ['## Runs', '', '| run_id | kind | bssid | essid | state | cleanup | hash ready | updated |',
              '|---|---|---|---|---|---|---|---|']
    for run in runs[:_MAX_LISTED]:
        lines.append('| ' + ' | '.join([esc(run['run_id']), esc(run['kind']), esc(run['bssid']),
                                        esc(run['essid']), esc(run['state']), esc(run['cleanup']),
                                        esc(run['hash22000_ready']), day(run['updated'])]) + ' |')
    if len(runs) > _MAX_LISTED:
        lines.append(f'\n_{len(runs) - _MAX_LISTED} older run(s) omitted._')
    lines.append('')
    if handshake:
        lines += ['## Handshake / PMKID evidence', '']
        for run in handshake:
            lines.append(f"- **{esc(run['run_id'])}** ({esc(run['kind'])}) method={esc(run['method'])} "
                         f"handshake={esc(run['handshake_captured'])} pmkid={esc(run['pmkid_captured'])} "
                         f"hash22000={esc(run['hash22000_ready'])} state={esc(run['state'])}")
            if run.get('capture_22000'):
                lines.append(f"  - 22000 file: `{esc(run['capture_22000'])}`")
            if run.get('capture_pcapng'):
                lines.append(f"  - pcapng: `{esc(run['capture_pcapng'])}`")
        lines.append('')
    lines += ['## Operator-reported findings', '']
    if findings:
        lines += [f'- {esc(f)}' for f in findings]
    else:
        lines.append('- (none supplied)')
    lines.append('')
    derived = []
    for run in runs:
        if run['cleanup'] not in ('ok', 'not_applicable', 'not_needed', None):
            derived.append(f"{run['run_id']}: adapter restoration unverified (cleanup={esc(run['cleanup'])})")
        if run['state'] in ('failed', 'interrupted', 'canceled'):
            derived.append(f"{run['run_id']}: run ended {esc(run['state'])}"
                           + (f" ({esc(run['error'])})" if run.get('error') else ''))
    lines += ['## Derived notes', '']
    lines += [f'- {d}' for d in derived[:20]] if derived else ['- (none)']
    lines += ['', '## Limits', '',
              '- Saved local evidence only; files, hashes and live radio state were not revalidated.',
              '- Operator findings are reported verbatim as given, never measured here.',
              '- No raw logs, keys, hashes or passwords are included.',
              '- "Not found" in any section is not proof of security.']
    return '\n'.join(lines) + '\n'


def report(base, ctx, args, session):
    fmt = args.get('format') or 'markdown'
    if fmt not in ('markdown', 'json'):
        return {'status': 'invalid_arguments'}
    title = str(args.get('title') or '')[:120]
    findings = [str(f)[:200] for f in (args.get('findings') or []) if isinstance(f, str) and str(f).strip()][:20]
    include_handshake = args.get('include_handshake') is True or args.get('include_handshake') in ('true', '1', 'yes')
    runs = _collect_runs(base, ctx, args)
    if runs is None:
        return {'status': 'no_matching_runs', 'read_only': True,
                'message': 'No saved run matches the given run_id/bssid/session filter.'}
    now = time.time()
    handshake = [r for r in runs if r['kind'] == 'wifi_capture' and include_handshake]
    audit = _audit_summary(base, ctx)
    try:
        scope_count = len(base['_wifi_scope']())
    except Exception:
        scope_count = 0
    if fmt == 'markdown':
        content = _markdown_report(title, now, runs, handshake, findings, audit, scope_count)
    else:
        content = {'title': title or 'Wi-Fi audit report',
                   'generated': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(now)),
                   'read_only': True, 'run_count': len(runs), 'scope_targets': scope_count,
                   'runs': runs, 'handshake_evidence': handshake,
                   'operator_reported_findings': findings, 'audit_summary': audit,
                   'limits': 'Saved local evidence only; no radio/VM revalidation. Operator findings verbatim. '
                             'No raw logs, keys, hashes or passwords.'}
    # Save a bounded copy under ~/.aunda/reports (private, 0700).
    saved = None
    try:
        state = base['_state']
        directory = state.directory('reports')
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
        run_id = base['uuid'].uuid4().hex[:12]
        if fmt == 'json':
            path = directory / f'report-{run_id}.json'
            with state.locked(path):
                state.write(path, content)
        else:
            path = directory / f'report-{run_id}.md'
            if not path.is_symlink():
                import tempfile
                fd, temporary = tempfile.mkstemp(prefix='.report-', dir=directory)
                try:
                    with os.fdopen(fd, 'w') as handle:
                        handle.write(content)
                    os.chmod(temporary, 0o600)
                    os.replace(temporary, path)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
        saved = str(path)
    except (OSError, ValueError):
        saved = None
    base['_audit'](ctx, {'ts': now, 'session': session, 'event': 'wifi_report', 'format': fmt,
                         'run_count': len(runs), 'saved': saved is not None, 'title': title[:80]})
    return {'status': 'ok', 'read_only': True, 'format': fmt, 'run_count': len(runs),
            'saved_path': saved, 'content': content,
            'limits': 'Read-only report from saved local evidence; nothing on air or in the VM was touched.'}


# ---- prune ------------------------------------------------------------------------------------

def _inventory(base, ctx, cutoff, now):
    """(items, protected_runs, crack_jobs_active). items: [{'kind','path','size','run_id','age_days'}]
    for every LOCAL file/dir older than cutoff that is not protected by a non-terminal job."""
    state = base['_state']
    jobs = _job_rows(base)
    protected = _protected_runs(base, ctx)
    crack_active = any(row.get('tool') == 'wifi_crack'
                       and str(row.get('state', '')) in _NON_TERMINAL
                       and _num(row.get('updated_at')) >= cutoff
                       for row in jobs.values())
    items = []

    def add(kind, path, run_id=None, size=None):
        try:
            mtime = path.lstat().st_mtime
        except OSError:
            return
        if mtime >= cutoff:
            return
        items.append({'kind': kind, 'path': str(path), 'run_id': run_id,
                      'size': _dir_size(path) if size is None else size,
                      'age_days': _age_days(mtime, now)})

    # 1. Capture metadata: ~/.aunda/cap-<run>.json
    aunda = state.directory('jobs').parent
    for path in sorted(aunda.glob('cap-*.json')):
        match = re.fullmatch(r'cap-([0-9a-f]{6,32})\.json', path.name)
        if not match or match.group(1) in protected:
            continue
        add('cap_meta', path, run_id=match.group(1))
    # 2. Artifact records (never audit.jsonl — it lives at the root and ends .jsonl).
    for item in _artifact_rows(base, ctx):
        if item['run_id'] in protected or item['mtime'] >= cutoff:
            continue
        items.append({'kind': 'artifact', 'path': str(item['path']), 'run_id': item['run_id'],
                      'size': item['row'] and _file_size(item['path']),
                      'age_days': _age_days(item['mtime'], now)})
    # 3. Job rows.
    try:
        for path in sorted(state.directory('jobs').glob('*.json')):
            row = state.read(path)
            if not (row and row.get('schema') == 1 and _RUN_ID.fullmatch(str(row.get('run_id', '')))):
                continue
            run_id = str(row['run_id'])
            if run_id in protected:
                continue
            add('job', path, run_id=run_id)
    except (OSError, ValueError):
        pass
    # 4. Staged evidence for mac cracking (digest-named; protected while any crack job is active).
    if not crack_active:
        try:
            for path in sorted(state.directory('evidence').glob('*')):
                if path.is_file() and not path.is_symlink():
                    add('evidence', path)
        except (OSError, ValueError):
            pass
    # 5. Mac crack job directories.
    try:
        crack_root = state.directory('crack')
        for path in sorted(crack_root.glob('crack-*')):
            match = re.fullmatch(r'crack-([0-9a-f]{6,32})', path.name)
            if not (match and path.is_dir() and not path.is_symlink()):
                continue
            if match.group(1) in protected:
                continue
            add('crack_dir', path, run_id=match.group(1), size=_dir_size(path))
    except (OSError, ValueError):
        pass
    items.sort(key=lambda item: (item['kind'], item['age_days']))
    totals = {'count': len(items), 'bytes': sum(item['size'] or 0 for item in items)}
    return items[:_MAX_LISTED], protected, crack_active, totals


def prune(base, ctx, args, session):
    action = args.get('action') or 'status'
    if action not in ('status', 'prune'):
        return {'status': 'invalid_arguments'}
    try:
        older = int(args.get('older_than', 30))
    except (TypeError, ValueError):
        return {'status': 'invalid_arguments'}
    if not 1 <= older <= 3650:
        return {'status': 'invalid_arguments'}
    dry = args.get('dry_run', True)
    if not isinstance(dry, bool):
        dry = dry in (True, 'true', '1', 'yes')
    if action == 'status':
        dry = True
    now = time.time()
    cutoff = now - older * 86400
    items, protected, crack_active, totals = _inventory(base, ctx, cutoff, now)
    total = totals['count']
    listing = {
        'status': 'ok', 'read_only': True, 'action': action, 'dry_run': dry,
        'cutoff_days': older, 'cutoff_age': f'records older than {older} days',
        'items': items, 'truncated': total > len(items), 'totals': totals,
        'protected_runs': sorted(protected), 'crack_jobs_active': crack_active,
        'never_touched': ['wifi-scope', 'keys.json', 'vm-ip', 'radio-locks', 'hints/', 'reports/',
                          'audit.jsonl', 'non-terminal or cancel-requested jobs'],
        'vm_note': 'VM /tmp/aunda_wifi captures are not pruned here; they clear when the VM reboots.',
    }
    if dry:
        listing['limits'] = ('Read-only inventory. Real deletion needs action=prune with dry_run=false '
                             'and an exact native-confirmed plan.')
        base['_audit'](ctx, {'ts': now, 'session': session, 'event': 'wifi_prune', 'dry_run': True,
                             'older_than': older, 'count': total})
        return listing

    # Real deletion: one-use ticket from the exact confirmed plan (guard grants it after clarify).
    clean = {k: v for k, v in args.items() if k != '_approval_ticket'}
    if not base['_scan'].action_consume(args.get('_approval_ticket'), session, 'wifi_prune', clean):
        start = {**clean, 'plan_id': base['uuid'].uuid4().hex[:12]}
        return base['_action_plan']('prune', start,
                                    f"delete {total} expired local evidence record(s) (~{_human_bytes(totals['bytes'])}) "
                                    f"older than {older} days; scope/keys/audit/hints/reports and non-terminal jobs untouched")
    # Recompute at deletion time; a job that went non-terminal since the plan is then protected.
    items, protected, _crack_active, _totals = _inventory(base, ctx, cutoff, time.time())
    state = base['_state']
    crack_root = state.directory('crack')
    removed, freed, errors = {'cap_meta': 0, 'artifact': 0, 'job': 0, 'evidence': 0, 'crack_dir': 0}, 0, 0
    for item in items:
        if item['run_id'] and item['run_id'] in protected:
            continue
        path = Path(item['path'])
        try:
            if item['kind'] == 'crack_dir':
                if path.parent != crack_root or not re.fullmatch(r'crack-[0-9a-f]{6,32}', path.name):
                    continue
                size = _dir_size(path)
                shutil.rmtree(path)
            else:
                if path.is_symlink():
                    continue
                size = _file_size(path)
                path.unlink()
            removed[item['kind']] += 1
            freed += size
        except OSError:
            errors += 1
    base['_audit'](ctx, {'ts': time.time(), 'session': session, 'event': 'wifi_prune', 'dry_run': False,
                         'older_than': older, 'removed': removed, 'bytes_freed': freed, 'errors': errors})
    return {'status': 'pruned', 'read_only': False, 'dry_run': False, 'older_than': older,
            'removed': removed, 'bytes_freed': freed, 'errors': errors,
            'protected_runs': sorted(protected),
            'limits': 'Only expired local records were deleted. VM /tmp captures clear on VM reboot. '
                      'Audit trail, scope, keys, hints and reports were not touched.'}
