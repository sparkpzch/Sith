"""Confirmed per-BSSID fragments only; no guessed defaults or full passwords."""
import re
import time

FIELDS = {'length', 'length_min', 'length_max', 'charset', 'prefix', 'suffix', 'words', 'is_phone_th', 'brand'}


def target(bssid):
    if not isinstance(bssid, str) or not re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', bssid.lower()):
        raise ValueError('Exact BSSID required for hint memory')
    return bssid.lower()


def validate(hints):
    if not isinstance(hints, dict) or hints.keys() - FIELDS:
        raise ValueError('Unknown hint fields; full passwords are not accepted')
    for k, v in hints.items():
        if k.startswith('length'):
            if isinstance(v, bool) or not isinstance(v, int) or not 8 <= v <= 63:
                raise ValueError('Invalid hint length')
        elif k == 'charset':
            if not isinstance(v, list) or any(c not in ('digit', 'lower', 'upper', 'symbol') for c in v):
                raise ValueError('Invalid hint charset')
        elif k == 'is_phone_th':
            if not isinstance(v, bool):
                raise ValueError('Invalid phone hint')
        elif k == 'words':
            if not isinstance(v, list) or len(v) > 16 or any(not isinstance(w, str) or len(w) > 32 for w in v):
                raise ValueError('Invalid context words')
        elif not isinstance(v, str) or len(v) > (7 if k in ('prefix', 'suffix') else 64):
            raise ValueError('Use short fragments, never a full password')
    length = hints.get('length', hints.get('length_min', 8))
    if len(hints.get('prefix', '')) + len(hints.get('suffix', '')) >= length:
        raise ValueError('Fragments must leave unknown password characters')
    return dict(hints)


def load(state, bssid):
    bssid = target(bssid)
    row = state.read(state.directory('hints') / (bssid.replace(':', '-') + '.json'))
    if not row or row.get('schema') != 1 or row.get('bssid') != bssid or not isinstance(row.get('provenance'), dict) or not row['provenance'].get('approval'):
        return {}
    try:
        return validate(row['hints'])
    except (KeyError, ValueError, TypeError):
        return {}


def diff(old, new):
    return {k: {'old': old.get(k), 'new': new.get(k)} for k in sorted(old.keys() | new.keys()) if old.get(k) != new.get(k)}


def merged(old, hints, clear):
    if not isinstance(clear, list) or any(k not in FIELDS for k in clear):
        raise ValueError('Invalid fields to clear')
    return validate({**{k: v for k, v in old.items() if k not in clear}, **validate(hints)})


def save(state, bssid, hints, clear, provenance, expected):
    bssid = target(bssid)
    path = state.directory('hints') / (bssid.replace(':', '-') + '.json')
    with state.locked(path):
        old = load(state, bssid)
        if old != expected:
            raise ValueError('Hints changed during confirmation; review again')
        new = merged(old, hints, clear)
        if not provenance.get('approval') or not provenance.get('session'):
            raise ValueError('Human confirmation required')
        state.write(path, {'schema': 1, 'bssid': bssid, 'hints': new,
                           'provenance': provenance, 'confirmed_at': time.time()})
    return new, diff(old, new)
