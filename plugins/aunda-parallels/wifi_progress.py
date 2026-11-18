"""Owned-job inventory. Status reads only; cancellation requires native confirmation."""
import re
import time

SCHEMA = {'name': 'wifi_progress', 'description': 'Read all known scan/capture/crack jobs. cancel proposes an exact native confirmation before signaling owned jobs; never deletes evidence.',
          'parameters': {'type': 'object', 'properties': {
              'action': {'type': 'string', 'enum': ['status', 'cancel'], 'default': 'status'},
              'run_id': {'type': 'string'}, 'all': {'type': 'boolean'},
              'jobs': {'type': 'array', 'items': {'type': 'string'}}, 'plan_id': {'type': 'string'}},
              'additionalProperties': False}}


def record(base, ctx, args, session, result):
    run_id = result.get('run_id')
    if not re.fullmatch('[0-9a-f]{6,32}', run_id or '') or args.get('action', 'start') in ('status', 'cancel', 'advise', 'methods', 'plan'):
        return
    kind = result.get('event') or ('wifi_scan' if 'device' in result else 'wifi_capture' if 'bssid' in result else 'wifi_crack')
    if kind not in ('wifi_scan', 'wifi_capture', 'wifi_crack'):
        return
    state = base['_state']
    path = state.directory('jobs') / (run_id + '.json')
    row = {'schema': 1, 'run_id': run_id, 'session': session, 'tool': kind,
           'backend': result.get('backend', args.get('backend', 'vm' if kind == 'wifi_capture' else result.get('device', 'mac'))),
           'state': result.get('state', result.get('status', 'unknown')), 'updated_at': time.time(),
           'cleanup': result.get('cleanup', 'unknown')}
    with state.locked(path):
        state.write(path, row)


def handle(base, ctx, args, session):
    state = base['_state']
    rows = []
    for path in sorted(state.directory('jobs').glob('*.json')):
        row = state.read(path)
        if (row and row.get('schema') == 1 and row.get('session') == session
                and re.fullmatch('[0-9a-f]{6,32}', row.get('run_id', ''))
                and row.get('tool') in ('wifi_scan', 'wifi_capture', 'wifi_crack')
                and row.get('backend') in ('mac', 'vm', 'parallels')):
            if not args.get('run_id') or args['run_id'] == row['run_id']:
                rows.append(row)
    if args.get('action', 'status') == 'cancel':
        if not args.get('run_id') and args.get('all') is not True:
            return {'error': 'Specify run_id or explicitly request all jobs'}
        clean = {k: v for k, v in args.items() if k != '_approval_ticket'}
        if not base['_scan'].action_consume(args.get('_approval_ticket'), session, 'wifi_progress', clean):
            start = {**clean, 'jobs': [r['run_id'] for r in rows], 'plan_id': base['uuid'].uuid4().hex[:12]}
            return base['_action_plan']('cancel', start, 'Stop only these owned jobs: ' + ', '.join(r['run_id'] for r in rows))
        if clean.get('jobs') != [r['run_id'] for r in rows]:
            return {'error': 'Job inventory changed; confirm the exact cancellation set again'}
    elif args.get('action', 'status') != 'status':
        return {'error': 'Unknown progress action'}
    results = []
    for row in rows:
        observed = dict(row)
        if row['tool'] != 'wifi_scan':
            try:
                data = base['_observe_owned_job'](ctx, row, session, cancel=args.get('action') == 'cancel')
                observed.update(data)
            except Exception:
                observed.update(state='unknown', cleanup='unknown', error='Status transport unavailable')
        results.append(observed)
    return {'status': 'ok', 'read_only': args.get('action', 'status') == 'status', 'jobs': results,
            'limits': 'Only recorded jobs owned by this session. Unknown does not mean stopped. No evidence removed.'}
