"""Discovery data and one-use human-choice capabilities. No hardware access on import."""
import csv
import io
import re
import secrets
import threading
import time

QUESTION = 'ต้องการสแกนด้วยอุปกรณ์ใด?'
CHOICES = ['Mac', 'VM']
_lock = threading.Lock()
_tickets = {}


def grant(session, device, call_id):
    if not session or device not in ('mac', 'vm') or not call_id:
        return None
    with _lock:
        now = time.monotonic()
        for key, value in list(_tickets.items()):
            if value[3] < now or value[0] == session:
                _tickets.pop(key)
        token = secrets.token_hex(32)
        _tickets[token] = (session, device, call_id, now + 120)
        return token


def consume(token, session, device, call_id=None):
    if not isinstance(token, str):
        return False
    with _lock:
        value = _tickets.pop(token, None)
    return bool(value and value[0] == session and value[1] == device and value[2] == call_id and value[3] >= time.monotonic())


def integer(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def normalize(rows, device, mode, observed=None):
    """One row per observed BSSID; unknown identity is never made selectable."""
    observed = observed if observed is not None else time.time()
    by_mac, invalid = {}, 0
    for row in rows:
        mac = str(row.get('bssid') or '').lower()
        if not re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', mac):
            invalid += 1
            continue
        signal = integer(row.get('signal', row.get('power')))
        if signal is not None and (signal >= 0 or signal == -1):
            signal = None
        freq = integer(row.get('frequency_mhz'))
        channel = integer(row.get('channel'))
        band = row.get('band') or ('2.4 GHz' if freq and 2400 <= freq < 2500 else
                                    '5 GHz' if freq and 4900 <= freq < 5925 else
                                    '6 GHz' if freq and 5925 <= freq <= 7125 else None)
        if channel is None and freq:
            channel = ((freq - 2407) // 5 if 2412 <= freq <= 2472 else 14 if freq == 2484 else
                       (freq - 5000) // 5 if 5000 <= freq < 5925 else
                       (freq - 5950) // 5 if 5955 <= freq <= 7115 else None)
        name = row.get('ssid', row.get('essid'))
        name = name if isinstance(name, str) else None
        state = row.get('ssid_state') or ('visible' if name else 'hidden' if name == '' else 'unknown')
        ap = dict(bssid=mac, ssid=name, ssid_state=state, essid=name or '(hidden)' if state == 'hidden' else name or '(unknown)',
                  channel=channel, frequency_mhz=freq, band=band, signal=signal, signal_unit='dBm',
                  power=signal, security=row.get('security', row.get('privacy')) or None,
                  privacy=row.get('security', row.get('privacy')) or None,
                  device=device, scan_mode=mode, backend='corewlan' if device == 'mac' else 'iw' if mode == 'managed' else 'airodump-ng',
                  observed_at=observed, timestamp_source='scan_result_received')
        previous = by_mac.get(mac)
        if previous:
            # Do not discard a revealed name or known measurement for an unknown duplicate.
            for key, val in ap.items():
                if val is not None and (key not in ('ssid', 'essid', 'ssid_state') or state == 'visible'):
                    previous[key] = val
        else:
            by_mac[mac] = ap
    return sorted(by_mac.values(), key=lambda a: (a['signal'] is not None, a['signal'] or -999), reverse=True), invalid


def parse_csv(text):
    rows, header = [], None
    reader = csv.reader(io.StringIO(text), skipinitialspace=True)
    raw_lines = text.splitlines()
    for cols in reader:
        if not cols:
            continue
        if cols[0].strip() == 'Station MAC':
            break
        if cols[0].strip() == 'BSSID':
            header = {v.strip().lower(): i for i, v in enumerate(cols)}
            continue
        if header is None:
            continue
        def get(key):
            i = header.get(key)
            return cols[i].strip() if i is not None and i < len(cols) else None
        name = get('essid')
        index = header.get('essid')
        if index is not None and len(cols) > len(header):
            # airodump versions may leave embedded SSID commas unquoted.
            tail = len(header) - index - 1
            raw_cols = next(csv.reader([raw_lines[reader.line_num - 1]], skipinitialspace=False))
            name = ','.join(raw_cols[index:len(raw_cols) - tail if tail else len(raw_cols)]).strip()
        rows.append(dict(bssid=get('bssid'), channel=get('channel'), essid=name,
                         power=get('power'), privacy=get('privacy')))
    if header is None or not {'bssid', 'essid', 'channel'}.issubset(header):
        raise ValueError('missing AP CSV header')
    return rows


def parse_iw(text):
    rows, row = [], None
    for line in text.splitlines():
        match = re.match(r'BSS ([0-9a-fA-F:]{17})(?:\(|\s|$)', line.strip())
        if match:
            row = {'bssid': match[1], 'security': None}
            rows.append(row)
        elif row is not None:
            line = line.strip()
            if line.startswith('SSID:'):
                # iw escapes arbitrary SSID bytes as \\xNN; decode bytes, not Unicode escapes.
                name = line[5:].lstrip(' ')
                data = bytearray()
                for part in re.split(r'(\\x[0-9a-fA-F]{2})', name):
                    data.extend(bytes([int(part[2:], 16)]) if re.fullmatch(r'\\x[0-9a-fA-F]{2}', part) else part.encode('utf-8'))
                row['ssid'] = data.decode('utf-8', errors='replace')
            elif line.startswith('freq:'):
                row['frequency_mhz'] = line.split(':', 1)[1].strip()
            elif line.startswith('signal:'):
                try:
                    row['signal'] = round(float(line.split()[1]))
                except (ValueError, IndexError):
                    pass
            elif line.startswith('RSN:'):
                row['security'] = 'RSN'
            elif line.startswith('WPA:'):
                row['security'] = 'WPA'
            elif 'Authentication suites:' in line:
                row['security'] = (row.get('security') or '') + ' ' + line.split(':', 1)[1].strip()
            elif line.startswith('capability:') and 'Privacy' in line:
                row['security'] = row.get('security') or 'Privacy (unknown)'
    if text.strip() and not rows:
        raise ValueError('unrecognized iw output')
    return rows


def diagnostics(text):
    """Stage identifiers and exit codes only; never echo command output or network names."""
    return [line[:160] for line in text.splitlines()
            if re.fullmatch(r'(?:STAGE|ERROR|REASON|CLEANUP|MODE|RC|STOPPED)=[A-Za-z0-9_.:= -]+', line)]

# Scan observations and action capabilities never grant scope by themselves.
_scans = {}
_actions = {}


def remember_scan(session, run_id, options):
    with _lock:
        if len(_scans) >= 128:
            _scans.pop(next(iter(_scans)))
        _scans[run_id] = (session, time.monotonic() + 120, options)


def scan_options(session, run_id):
    with _lock:
        row = _scans.get(run_id)
        return list(row[2]) if row and row[0] == session and row[1] >= time.monotonic() else []


def recent(session):
    """Read-only view of this session's live scan cache: [(run_id, ttl_seconds, options)]."""
    with _lock:
        now = time.monotonic()
        out = []
        for run_id, row in _scans.items():
            if row[0] != session or row[1] < now:
                continue
            out.append((run_id, row[1] - now, list(row[2])))
        return out


def action_grant(session, tool, args):
    import json
    with _lock:
        now = time.monotonic()
        for key, row in list(_actions.items()):
            if row[3] < now:
                _actions.pop(key, None)
        if len(_actions) >= 128:
            _actions.pop(next(iter(_actions)))
        token = secrets.token_hex(32)
        _actions[token] = (session, tool, json.dumps(args, sort_keys=True), now + 120)
        return token


def action_consume(token, session, tool, args):
    import json
    if not isinstance(token, str):
        return False
    with _lock:
        row = _actions.pop(token, None)
    return bool(row and row[:3] == (session, tool, json.dumps(args, sort_keys=True)) and row[3] >= time.monotonic())


def invalidate_scans(session):
    with _lock:
        for key, row in list(_scans.items()):
            if row[0] == session:
                _scans.pop(key, None)
