#!/usr/bin/env python3
"""Select a compatible installed Python, then run the explicitly requested checks.

This bootstrap intentionally supports Python 3.9. No install or PATH mutation.
"""
import argparse
import glob
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MINIMUM = (3, 10)


def select_python(override=None):
    explicit = override or os.environ.get('SITH_VERIFY_PYTHON')
    candidates = [explicit] if explicit else [
        sys.executable,
        *[shutil.which('python3.' + str(minor)) for minor in range(20, 9, -1)],
        *sorted(glob.glob('/opt/homebrew/opt/python@3.*/libexec/bin/python3'), reverse=True),
        *sorted(glob.glob('/usr/local/opt/python@3.*/libexec/bin/python3'), reverse=True),
        *sorted(glob.glob('/Library/Frameworks/Python.framework/Versions/3.*/bin/python3'), reverse=True),
        shutil.which('python3'),
    ]
    failures = []
    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            probe = subprocess.run([candidate, '-c', 'import json,sys; print(json.dumps(list(sys.version_info[:3])))'],
                                   capture_output=True, text=True, timeout=10, check=True)
            version = json.loads(probe.stdout)
            if tuple(version[:2]) >= MINIMUM:
                return candidate
            failures.append(str(candidate) + ': Python ' + '.'.join(map(str, version)))
        except (OSError, subprocess.SubprocessError, ValueError, TypeError) as error:
            failures.append(str(candidate) + ': ' + type(error).__name__)
    raise RuntimeError('Python >=3.10 is required for native Hermes checks. Select an installed interpreter with '
                       '--python /absolute/path/to/python3 or SITH_VERIFY_PYTHON. No packages were installed. '
                       'Candidates: ' + ('; '.join(failures) or 'none found'))


def commands(python, scope):
    if scope == 'wifi-offline':
        return [[python, '-m', 'unittest', 'discover', '-s', 'evals', '-p', 'test_wifi*.py', '-v'],
                [python, 'scripts/verify_wifi_audit.py', '--offline', '--workflow-optimization']]
    if scope == 'full-self-test':
        return [[python, '-m', 'unittest', 'discover', '-s', 'evals', '-p', 'test_*.py', '-v']]
    raise ValueError('unknown verification scope: ' + scope)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python', help='installed Python >=3.10 (overrides SITH_VERIFY_PYTHON)')
    parser.add_argument('scope', choices=('wifi-offline', 'full-self-test'))
    args = parser.parse_args(argv)
    try:
        python = select_python(args.python)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
        print('Verification interpreter: ' + python, flush=True)
        for command in commands(python, args.scope):
            print('Command: ' + json.dumps(command), flush=True)
            result = subprocess.run(command, cwd=ROOT, env=env)
            print('Exit code: ' + str(result.returncode), flush=True)
            if result.returncode:
                return result.returncode if result.returncode > 0 else 1
        return 0
    except (RuntimeError, OSError) as error:
        print('UNVERIFIED: ' + str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
