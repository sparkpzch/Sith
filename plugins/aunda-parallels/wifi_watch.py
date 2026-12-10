"""Passive RF observation: rogue-AP heuristics, evil-twin candidates, deauth activity records.

TX-only in origin: this module never transmits a frame, never starts an AP and never
deauthenticates. It merges two READ-ONLY sources: the session's live scan cache (fresh
options, <=120s TTL) and saved wifi_capture artifacts (bssid/essid/channel/deauth runs).
Active confirmation of a candidate is a SEPARATE wifi_mitm plan (evil_twin / deauth),
gated by its own scope check, human confirmation and budget.
"""
import re
import time

SCHEMA = {
    'name': 'wifi_watch',
    'description': 'Passive RF watch over the live scan cache and saved capture artifacts: rogue AP heuristics (duplicate ESSID on a different BSSID/channel), evil-twin candidates, locally-administered BSSIDs, channel hopping and deauth activity records. Read-only: never transmits, never starts an AP; active confirmation is a separate wifi_mitm plan with its own scope check and confirmation.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['status', 'run'], 'default': 'status'},
        'bssid': {'type': 'string'}, 'essid': {'type': 'string'},
        'window_minutes': {'type': 'number'}, 'max_runs': {'type': 'number'},
    }, 'additionalProperties': False},
}

MAX_WINDOW_MIN = 120
MAX_MAX_RUNS = 20
DEFAULT_WINDOW_MIN = 30
DEFAULT_MAX_RUNS = 5
DEAUTH_BURST_SECONDS = 60
DEAUTH_BURST_MIN = 3  # below this a "burst" is just normal tool use
_PLACEHOLDER_ESSID = {'(hidden)', '(unknown)', ''}


def _is_locally_administered(bssid):
    """IEEE 802 locally-administered address bit (bit 1 of the first octet): soft/fake-AP marker."""
    try:
        return bool(int(bssid[:2], 16) & 0x02)
    except ValueError:
        return False


def _num(value, low, high, default=None):
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if low <= number <= high:
        return int(number) if float(number).is_integer() else number
    return default


def _is_bssid(value):
    return bool(isinstance(value, str) and re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', value.lower()))


def _observations(base, ctx, window_minutes, max_runs, session, bssid_filter, essid_filter):
    """Merged per-BSSID observations from the live scan cache and saved capture records."""
    rows = {}
    cutoff = time.time() - window_minutes * 60

    def row_for(bssid):
        return rows.setdefault(bssid, {
            'bssid': bssid, 'essids': set(), 'channels': set(), 'security': set(),
            'observed_at': [], 'rssi': [], 'sources': set(), 'deauth_runs': 0,
            'deauth_times': [], 'probe_ssids': set()})

    def add(bssid, essid, channel, rssi, security, ts, source, deauth=False):
        row = row_for(bssid)
        row['sources'].add(source)
        if isinstance(essid, str) and essid.strip().lower() not in _PLACEHOLDER_ESSID:
            row['essids'].add(essid.strip())
        channel = _num(channel, 1, 200, None)
        if channel:
            row['channels'].add(channel)
        rssi = _num(rssi, -100, 0, None)
        if rssi is not None:
            row['rssi'].append(rssi)
        if security and str(security).strip():
            row['security'].add(str(security).strip())
        ts = _num(ts, 0, time.time() + 86400, None)
        if ts:
            row['observed_at'].append(float(ts))
        if deauth:
            row['deauth_runs'] += 1
            if ts:
                row['deauth_times'].append(float(ts))
        return row

    # 1) Live scan cache (fresh options from this session's recent wifi_scan calls).
    scan = base.get('_scan')
    live = getattr(scan, 'recent', None)
    if callable(live):
        try:
            for _run_id, _ttl, options in live(session):
                for ap in options or []:
                    if not isinstance(ap, dict):
                        continue
                    bssid = str(ap.get('bssid') or '').lower()
                    if not _is_bssid(bssid):
                        continue
                    if bssid_filter and bssid != bssid_filter:
                        continue
                    if essid_filter and str(ap.get('ssid') or '').lower() != essid_filter:
                        continue
                    add(bssid, ap.get('ssid') or ap.get('essid'), ap.get('channel'),
                        ap.get('signal', ap.get('power')), ap.get('security', ap.get('privacy')),
                        ap.get('observed_at'), 'scan_cache')
        except Exception:
            pass

    # 2) Saved capture artifacts (persistent, windowed, session-scoped).
    getter = base.get('_artifacts_base')
    if callable(getter):
        root = getter(ctx)
        try:
            from pathlib import Path
            root = Path(root)
            paths = sorted(root.rglob('*.json'),
                           key=lambda p: p.stat().st_mtime if p.is_file() else 0, reverse=True)
        except OSError:
            paths = []
        used = 0
        for path in paths:
            if used >= max_runs:
                break
            try:
                if not path.is_file() or path.stat().st_mtime < cutoff:
                    continue
                import json
                data = json.loads(path.read_text())
            except Exception:
                continue
            if not isinstance(data, dict) or data.get('event') != 'wifi_capture':
                continue
            if session and data.get('session_id') and data.get('session_id') != session:
                continue
            bssid = str(data.get('bssid') or '').lower()
            if not _is_bssid(bssid):
                continue
            if bssid_filter and bssid != bssid_filter:
                continue
            essid = data.get('essid') or data.get('observed_essid')
            if essid_filter and str(essid or '').lower() != essid_filter:
                continue
            used += 1
            add(bssid, essid, data.get('channel'), None, data.get('security'),
                data.get('ts'), 'capture_record', deauth=bool(data.get('deauth')))
            for sibling in data.get('related_bssids') or []:
                if isinstance(sibling, dict) and _is_bssid(str(sibling.get('bssid', ''))):
                    sib = row_for(str(sibling['bssid']).lower())
                    sib['sources'].add('related_bssids')
                    if str(essid or '').strip():
                        sib['essids'].add(str(essid).strip())
    return rows


def _findings(rows):
    """Rogue-AP / evil-twin heuristics over merged observations."""
    findings = []
    by_essid = {}
    for bssid, row in rows.items():
        for essid in row['essids']:
            entry = by_essid.setdefault(essid.lower(), {'display': essid, 'bssids': []})
            entry['bssids'].append(bssid)
    for _key, entry in sorted(by_essid.items()):
        bssids = entry['bssids']
        if len(bssids) < 2:
            continue
        channels = sorted({ch for b in bssids for ch in rows[b]['channels']})
        findings.append({
            'kind': 'duplicate_essid', 'essid': entry['display'], 'bssids': sorted(bssids),
            'channels': channels, 'severity': 'medium',
            'detail': f"ESSID {entry['display']!r} observed on {len(bssids)} BSSIDs (channels {channels or '?'}) — "
                      "possible rogue/evil twin or a second legit AP; confirm passively before any active test.",
        })
    for bssid, row in sorted(rows.items()):
        reasons = []
        if _is_locally_administered(bssid):
            reasons.append('locally-administered (fake/soft-AP) BSSID bit set')
        if len(row['channels']) > 1:
            reasons.append(f"channel hopping {sorted(row['channels'])}")
        if reasons:
            findings.append({'kind': 'suspicious_bssid', 'bssid': bssid,
                             'essid': sorted(row['essids'])[0] if row['essids'] else None,
                             'channels': sorted(row['channels']), 'severity': 'medium',
                             'detail': f"{bssid}: {'; '.join(reasons)}"})
    return findings


def _deauth_activity(rows):
    """Deauth runs recorded in saved capture artifacts (our own records, not air measurements)."""
    report = []
    now = time.time()
    for bssid, row in sorted(rows.items()):
        times = row['deauth_times']
        if not times:
            continue
        burst = [t for t in times if t >= now - DEAUTH_BURST_SECONDS]
        entry = {'bssid': bssid, 'essid': sorted(row['essids'])[0] if row['essids'] else None,
                 'deauth_runs_recorded': len(times), 'severity': 'info',
                 'detail': f"{bssid}: {len(times)} deauth run(s) recorded in saved capture artifacts"}
        if len(burst) >= DEAUTH_BURST_MIN:
            entry.update(severity='high',
                         detail=f"{bssid}: {len(burst)} deauth runs within {DEAUTH_BURST_SECONDS}s "
                                "(burst heuristic over recorded runs — active confirmation needs a "
                                "separate wifi_mitm deauth plan with confirmation)")
        report.append(entry)
    return report


def _probe_summary(rows):
    """Probe-request SSIDs when a record happens to carry them (current scans/captures do not)."""
    return [{'bssid': bssid, 'probed_ssids': sorted(row['probe_ssids'])}
            for bssid, row in sorted(rows.items()) if row['probe_ssids']]


def status(base, args):
    return {
        'status': 'ok', 'read_only': True,
        'window_minutes': {'default': DEFAULT_WINDOW_MIN, 'max': MAX_WINDOW_MIN},
        'max_runs': {'default': DEFAULT_MAX_RUNS, 'max': MAX_MAX_RUNS},
        'sources': ['live scan cache (this session, <=120s TTL)', 'saved wifi_capture artifacts'],
        'what_it_checks': ['duplicate_essid (rogue/evil-twin candidates)', 'suspicious_bssid '
                           '(locally-administered prefix, channel hopping)',
                           'deauth activity records (burst heuristic)', 'probe tracking when recorded'],
        'what_it_never_does': ['transmit any frame', 'start an AP', 'deauth anyone',
                               'change scope or radio state'],
        'next_step': "wifi_watch(action='run') reads saved evidence; a confirmed candidate is tested with "
                     "a separate wifi_mitm(action='evil_twin'|'deauth') plan.",
    }


def run(base, ctx, args, session):
    window = _num(args.get('window_minutes'), 1, MAX_WINDOW_MIN, DEFAULT_WINDOW_MIN)
    max_runs = _num(args.get('max_runs'), 1, MAX_MAX_RUNS, DEFAULT_MAX_RUNS)
    bssid = str(args.get('bssid') or '').lower() or None
    if bssid and not _is_bssid(bssid):
        return {'status': 'invalid_arguments'}
    essid = str(args.get('essid') or '') or None
    if essid and len(essid) > 64:
        return {'status': 'invalid_arguments'}
    rows = _observations(base, ctx, window, max_runs, session, bssid, essid)
    findings = _findings(rows) + _deauth_activity(rows)
    result = {
        'status': 'ok', 'read_only': True, 'passive_only': True,
        'window_minutes': window,
        'bssids_observed': len(rows),
        'observations': {b: {'essid': sorted(r['essids']) or None, 'channels': sorted(r['channels']),
                             'security': sorted(r['security']), 'sources': sorted(r['sources']),
                             'rssi_dbm': [min(r['rssi']), max(r['rssi'])] if r['rssi'] else None,
                             'last_observed': max(r['observed_at']) if r['observed_at'] else None,
                             'deauth_runs_recorded': r['deauth_runs']}
                         for b, r in sorted(rows.items())},
        'findings': findings,
        'probe_tracking': _probe_summary(rows),
        'limits': ['passive only: observations come from the scan cache and saved capture records; '
                   'an AP that never appeared in either is not seen',
                   'deauth activity is a record-based heuristic over saved capture runs, not an air measurement',
                   'current scan/capture records carry no probe-request SSIDs, so probe_tracking is '
                   'usually empty; a dedicated pcap pass would be needed',
                   'active confirmation (evil twin / deauth / MITM) needs its own wifi_mitm plan, '
                   'scope check, native confirmation and budget'],
    }
    try:
        base['_audit'](ctx, {'event': 'wifi_watch', 'status': 'ok', 'bssids': len(rows),
                             'findings': len(findings), 'session': session})
    except Exception:
        pass
    return result


def dispatch(base, ctx, args, session):
    action = str(args.get('action') or 'status').lower()
    if action == 'status':
        return status(base, args)
    if action == 'run':
        return run(base, ctx, args, session)
    return {'status': 'invalid_arguments'}
