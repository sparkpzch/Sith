"""Bounded measured-only cache, keyed by identity obtained on the selected backend."""
import hashlib
import json
import math
import re
import time

TTL = 3600
MAX_RECORDS = 32


def key(identity):
    required = ('backend', 'instance', 'devices', 'version', 'binary', 'options', 'mode')
    if (not isinstance(identity, dict) or any(k not in identity for k in required)
            or identity['backend'] not in ('mac', 'vm') or identity['mode'] not in (22000, 5500)
            or any(not identity[k] or str(identity[k]).lower() == 'unknown'
                   for k in ('instance', 'devices', 'version', 'binary'))):
        raise ValueError('Incomplete benchmark identity')
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def parse_speed(text):
    devices, aggregates = {}, []
    for device, number, unit in re.findall(r'Speed\.#([0-9]+|\*)\.*:\s*([\d.]+)\s*([kMGT]?)H/s', text or '', re.I):
        value = float(number) * {'': 1, 'k': 1e3, 'm': 1e6, 'g': 1e9, 't': 1e12}[unit.lower()]
        if not math.isfinite(value) or value <= 0:
            return None
        if device == '*':
            aggregates.append(value)
        else:
            devices[device] = value
    return aggregates[-1] if aggregates else sum(devices.values()) or None


def get(state, identity):
    path = state.directory('benchmarks') / (key(identity) + '.json')
    row = state.read(path)
    if not row:
        return None
    rate, stamp = row.get('hashrate_hs'), row.get('measured_at')
    if (row.get('schema') != 1 or row.get('identity') != identity
            or isinstance(rate, bool) or not isinstance(rate, (int, float))
            or not math.isfinite(rate) or rate <= 0
            or isinstance(stamp, bool) or not isinstance(stamp, (int, float))
            or not math.isfinite(stamp) or not 0 <= time.time() - stamp < TTL):
        return None
    return row


def save(state, identity, rate):
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate <= 0:
        raise ValueError('Invalid measurement')
    path = state.directory('benchmarks') / (key(identity) + '.json')
    with state.locked(path):
        records = sorted((p for p in path.parent.glob('*.json') if not p.is_symlink()), key=lambda p: p.stat().st_mtime)
        # Only owned, schema-validated cache records are eligible for eviction.
        owned = [p for p in records if re.fullmatch('[0-9a-f]{64}.json', p.name)
                 and (state.read(p) or {}).get('schema') == 1]
        for old in owned[:max(0, len(owned) - MAX_RECORDS + (path not in owned))]:
            old.unlink()
        row = {'schema': 1, 'identity': identity, 'hashrate_hs': rate, 'measured_at': time.time()}
        state.write(path, row)
    return row
