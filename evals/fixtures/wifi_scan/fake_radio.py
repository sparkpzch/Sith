#!/usr/bin/env python3
"""Isolated subprocess hardware double; refuses unknown commands instead of delegating."""
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

root = Path(os.environ['WIFI_FAKE_ROOT'])
name = Path(sys.argv[0]).name
args = sys.argv[1:]
statefile = root / 'state.json'
state = json.loads(statefile.read_text()) if statefile.exists() else {'type': 'managed', 'up': False, 'power': 'on'}
with (root / 'calls').open('a') as log:
    log.write(name + ' ' + ('<bounded shell>' if name == 'timeout' and 'bash' in args else ' '.join(args)) + '\n')

def save():
    statefile.write_text(json.dumps(state))

if name == 'sudo':
    args = args[1:] if args[0] == '-n' else args
    if args == ['true']:
        sys.exit(1 if os.environ.get('FAKE_DENIED') else 0)
    os.execvp(args[0], args)
elif name == 'timeout':
    # Test-double deadlines are short, but actual subprocess timeout/TERM behavior is exercised.
    index = 0
    while args[index].startswith('-'):
        if args[index] in ('-k', '--signal'):
            index += 2
        else:
            index += 1
    seconds = float(args[index]); command = args[index+1:]
    seconds = 0.3 if command and command[0] == 'sudo' and 'scan' in command else seconds
    proc = subprocess.Popen(command)
    if os.environ.get('FAKE_CANCEL') and command and command[0] == 'sudo' and 'scan' in command:
        os.kill(os.getppid(), signal.SIGTERM)
    try:
        sys.exit(proc.wait(timeout=seconds))
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill(); proc.wait()
        sys.exit(124)
elif name == 'readlink':
    print('/fake/phy9')
elif name == 'flock':
    try:
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(1)
elif name == 'airmon-ng':
    if args[0] == 'start':
        if os.environ.get('FAKE_MONITOR'):
            state['type'] = 'monitor'; save()
        else:
            sys.exit(7)
    else:
        if not os.environ.get('FAKE_RESTORE_FAIL'):
            state['type'] = 'managed'; save()
elif name == 'ip':
    if args[:3] == ['-o', 'link', 'show']:
        print('9: wlan9: <BROADCAST' + (',UP' if state['up'] else '') + '>')
    elif args[:3] == ['link', 'set', 'dev']:
        state['up'] = args[-1] == 'up'; save()
    else:
        sys.exit(70)
elif name == 'iwconfig':
    if args not in (['wlan9', 'power', 'off'], ['wlan9', 'power', 'on']):
        sys.exit(70)
    if not os.environ.get('FAKE_LEGACY_POWER'):
        sys.exit(95)
    state['power'] = args[-1]; save()
elif name == 'iw':
    if args == ['dev']:
        print('phy#9\n\tInterface wlan9\n\t\ttype ' + state['type'])
    elif args[:1] == ['phy']:
        if args != ['phy', 'phy9', 'info']:
            sys.exit(70)
        if os.environ.get('FAKE_PHY_UNKNOWN'):
            print('private driver detail', file=sys.stderr); sys.exit(9)
        print('Band 1:\n * 2412 MHz [1] (20.0 dBm)')
        if not os.environ.get('FAKE_SINGLE_BAND'):
            print('Band 2:\n * 5180 MHz [36] ' + ('(disabled)' if os.environ.get('FAKE_DISABLED_5G') else '(20.0 dBm)'))
    elif args == ['dev', 'wlan9', 'info']:
        print('Interface wlan9\n\ttype ' + state['type'] + '\n\tchannel 1 (2412 MHz)')
    elif args[-1] == 'link':
        print('Not connected.')
    elif args[-2:] == ['get', 'power_save']:
        if os.environ.get('FAKE_POWER_UNKNOWN'):
            sys.exit(95)
        print('Power save: ' + state['power'])
    elif args[-1] == 'scan':
        if os.environ.get('FAKE_SCAN_TIMEOUT'):
            time.sleep(3)
        if os.environ.get('FAKE_SCAN_FAIL'):
            sys.exit(9)
        print((root / 'managed.txt').read_text())
    elif args[-3:-1] == ['set', 'type']:
        if args[-1] == 'monitor' and not os.environ.get('FAKE_MONITOR'):
            sys.exit(8)
        if os.environ.get('FAKE_RESTORE_FAIL') and args[-1] == 'managed':
            state['type'] = 'broken'; save(); sys.exit(9)
        state['type'] = args[-1]; save()
    elif args[-3:-1] == ['set', 'power_save']:
        if os.environ.get('FAKE_ALL_IW_POWER_FAIL') or (os.environ.get('FAKE_POWER_FAIL') and args[-1] == 'off'):
            print('not supported: private driver detail', file=sys.stderr); sys.exit(95)
        if os.environ.get('FAKE_POWER_RESTORE_FAIL') and args[-1] == 'on':
            sys.exit(9)
        state['power'] = args[-1]; save()
    else:
        sys.exit(70)
elif name == 'airodump-ng':
    if os.environ.get('FAKE_MONITOR_SCAN_FAIL'):
        sys.exit(9)
    output = Path(args[args.index('-w') + 1] + '-01.csv')
    output.write_text((root / 'monitor.csv').read_text())
else:
    sys.exit(71)
