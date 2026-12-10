"""Read saved capture evidence and recommend independent audit paths; no radio/SSH."""
import json
import math
import re
from pathlib import Path


SCHEMA = {
    'name': 'wifi_assess',
    'description': 'Read the latest saved Wi-Fi capture (across local sessions), or an exact run_id/BSSID. Diagnose capture failures and explain PMKID, handshake, WPS, controlled lab, router configuration and readiness/reporting paths. No scans, network requests, cracking or active tests. Supplied security/WPS values are operator reports, not measured findings.',
    'parameters': {'type': 'object', 'properties': {
        'run_id': {'type': 'string'}, 'bssid': {'type': 'string'},
        'security': {'type': 'string', 'enum': ['unknown', 'wpa2_psk', 'sae_only', 'enterprise', 'mixed']},
        'wps': {'type': 'string', 'enum': ['unknown', 'enabled', 'disabled', 'locked']},
    }, 'additionalProperties': False},
}


def assess(base, args):
    run_id = args.get('run_id', '')
    bssid = args.get('bssid', '')
    if not isinstance(bssid, str):
        return {'status': 'invalid_arguments'}
    bssid = bssid.lower()
    security, wps = args.get('security', 'unknown'), args.get('wps', 'unknown')
    if (not isinstance(run_id, str) or (run_id and not re.fullmatch(r'[0-9a-f]{6,32}', run_id))
            or (bssid and not re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', bssid))
            or security not in SCHEMA['parameters']['properties']['security']['enum']
            or wps not in SCHEMA['parameters']['properties']['wps']['enum']):
        return {'status': 'invalid_arguments'}
    rows, skipped = [], 0
    base = Path(base).expanduser()
    try:
        for path in base.glob('*/*.json'):
            try:
                # Never follow artifact symlinks outside the configured evidence directory.
                if not path.resolve().is_relative_to(base.resolve()):
                    continue
                if path.stat().st_size > 1024 * 1024:
                    skipped += 1
                    continue
                row = json.loads(path.read_text())
                if not isinstance(row, dict) or row.get('event') != 'wifi_capture':
                    continue
                if run_id and row.get('run_id') != run_id:
                    continue
                if bssid and str(row.get('bssid', '')).lower() != bssid:
                    continue
                stamp = row.get('ts')
                if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or not math.isfinite(stamp):
                    skipped += 1
                    continue
                rows.append((stamp, str(path), row))
            except (OSError, ValueError, TypeError):
                skipped += 1
    except OSError:
        return {'status': 'evidence_unreadable'}
    if not rows:
        return {'status': 'no_saved_capture', 'skipped_records': skipped,
                'next_step': 'Choose a saved capture run. No scan or capture was started.'}
    _, source, row = max(rows, key=lambda item: (item[0], item[1]))
    raw = str(row.get('raw_tail', ''))
    findings = []
    failed = bool(row.get('error')) or row.get('state') == 'failed'
    # Legacy captures lacked RC diagnostics. Do not reclassify an aborted tool as an AP defense.
    if re.search(r'\b(?:Aborted|Segmentation fault|core dumped)\b', raw, re.I):
        failed = True
        findings.append('capture_backend_crashed')
    if failed:
        findings.append('resolve_backend_error_before_interpreting_AP_behavior')
    if row.get('state') in ('canceled', 'interrupted', 'running'):
        findings.append('capture_incomplete')
    if row.get('cleanup') != 'ok':
        findings.append('adapter_restoration_unverified')
    if row.get('power_save') == 'on' or 'POWERSAVE=on' in raw:
        findings.append('power_save_remained_on_possible_capture_loss')
    ready = row.get('hash22000_ready') is True and not failed
    if row.get('handshake_captured') is True and not ready:
        findings.append('handshake_indicator_without_usable_hash')
    if not ready:
        findings.append('no_verified_offline_password_test_input')
    psk = security == 'wpa2_psk'
    return {
        'status': 'ok', 'read_only': True, 'source': source,
        'selection': 'latest_matching_saved_capture_across_local_sessions',
        'skipped_records': skipped,
        'evidence': {key: row.get(key) for key in (
            'run_id', 'ts', 'method', 'state', 'cleanup', 'hash22000_ready',
            'handshake_captured', 'pmkid_captured')},
        'findings': findings, 'usable_hash_reported': ready,
        'limits': 'Saved evidence only; files/hash contents and current radio state have not been revalidated. Missing method in older records remains unknown. No raw logs, keys or hashes are returned.',
        'operator_reported': {'security': security, 'wps': wps},
        'paths': {
            'pmkid': {'availability': 'observed_in_saved_run' if row.get('pmkid_captured') is True and ready else 'unknown',
                      'bypass': 'No generic way to force a non-disclosing AP to provide a PSK-derived PMKID. A timeout, crash or cancellation does not prove PMKID is disabled.',
                      'next_step': 'Check AP security, channel, adapter and capture diagnostics. Any new active attempt requires its own scoped approval.'},
            'handshake': {'availability': 'candidate' if psk else 'requires_security_classification',
                          'next_step': 'For confirmed WPA2-PSK, capture a normal reconnect by an owner-controlled test client; require a verified 22000 file. SAE-only and Enterprise need a different assessment.'},
            'wps': {'availability': 'not_applicable' if wps == 'disabled' else 'stop_locked' if wps == 'locked' else 'configuration_review',
                    'next_step': 'Verify WPS enablement, model and firmware locally. Enabled WPS alone is not proof of Pixie-Dust susceptibility. Respect lockout; no PIN attempts or lockout bypass are started.'},
            'lab': {'availability': 'separate_controlled_test',
                    'next_step': 'Use wifi_mitm plan for owned test clients to assess association behavior: 2.4/5 GHz channels, open|wpa2|sae (WPA3-Personal) security, and downgrade_test (re-broadcast a reference SSID with weaker security to observe client downgrade behavior). Records association/counters; credential portals and TLS decryption are not implemented.'},
            'watch': {'availability': 'wifi_watch',
                      'next_step': 'wifi_watch passively merges the live scan cache and saved capture artifacts to flag duplicate-ESSID/evil-twin candidates, suspicious BSSIDs and recorded deauth bursts. Read-only, no TX; active confirmation is a separate wifi_mitm plan with its own scope check and approval.'},
            'router': {'availability': 'owner_admin_review',
                       'next_step': 'Use the supported admin/recovery interface; inventory exact model/firmware and vendor advisories, review WAN management, WPS, UPnP, SNMP and TR-069 exposure. Service presence alone is not a vulnerability. No login guesses, exploitation or configuration export is performed.'},
            'readiness': {'availability': 'wifi_preflight',
                          'next_step': 'Before a pass, wifi_preflight(depth=local|full) checks scope authorization, private state dirs, Mac hashcat/wordlist/rule and (full only) a read-only SSH VM probe (interface, capture tools, sudo, disk). Read-only: results never grant scope and start no job.'},
            'reporting': {'availability': 'wifi_report / wifi_prune',
                          'next_step': 'wifi_report builds a markdown/JSON engagement report from saved local evidence (operator findings verbatim and labeled; measured and reported facts never mixed). wifi_prune inventories age-expired local evidence; real deletion needs an exact confirmed plan. wifi-scope, keys, audit trail, hints, reports and non-terminal jobs are never pruned.'},
        },
    }


def recommend(security):
    """Operator classification is explicit; missing radio capabilities remain unknown."""
    if security not in ('unknown', 'wpa2_psk', 'sae_only', 'enterprise', 'mixed'):
        raise ValueError('Unknown security classification')
    return {'security': security, 'provenance': 'operator_reported',
            'method': 'handshake' if security == 'wpa2_psk' else None,
            'reason': ('Observe an owner-controlled normal client reconnect; no automatic deauth. PMKID is a separately approved active alternative with unknown support.'
                       if security == 'wpa2_psk' else 'Classify security/configuration with the owner; the WPA2 offline route is not established.'),
            'unknowns': ['client_presence', 'injection_capability', 'pmf', 'wps', 'pmkid_support'],
            'capture_ready': False}
