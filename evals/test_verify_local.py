"""Verification bootstrap selection and failure propagation (no real child checks)."""
import importlib.util
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('verify_local', Path(__file__).resolve().parents[1] / 'scripts/verify_local.py')
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


class InterpreterSelection(unittest.TestCase):
    def test_explicit_compatible_interpreter(self):
        with mock.patch.object(verify.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '[3, 14, 0]', '')) as run:
            self.assertEqual(verify.select_python('/installed/python'), '/installed/python')
        self.assertEqual(run.call_args.args[0][0], '/installed/python')

    def test_old_override_fails_without_fallback(self):
        with mock.patch.object(verify.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '[3, 9, 0]', '')) as run:
            with self.assertRaisesRegex(RuntimeError, 'Python >=3.10.*--python'):
                verify.select_python('/old/python')
        self.assertEqual(run.call_count, 1)

    def test_missing_environment_override_is_actionable(self):
        with mock.patch.dict(os.environ, {'SITH_VERIFY_PYTHON': '/missing/python'}), \
             mock.patch.object(verify.subprocess, 'run', side_effect=FileNotFoundError):
            with self.assertRaisesRegex(RuntimeError, 'SITH_VERIFY_PYTHON'):
                verify.select_python()

    def test_discovery_rejects_bootstrap_39_and_selects_compatible(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(verify.shutil, 'which', side_effect=lambda name: '/installed/python3.14' if name == 'python3.14' else None), \
             mock.patch.object(verify.glob, 'glob', return_value=[]), \
             mock.patch.object(verify.subprocess, 'run', side_effect=[
                 subprocess.CompletedProcess([], 0, '[3, 9, 0]', ''),
                 subprocess.CompletedProcess([], 0, '[3, 14, 0]', '')]):
            self.assertEqual(verify.select_python(), '/installed/python3.14')

    def test_scopes_are_separate_and_failures_propagate(self):
        self.assertEqual(len(verify.commands('/python', 'wifi-offline')), 2)
        full = verify.commands('/python', 'full-self-test')
        self.assertEqual(len(full), 1)
        self.assertIn('test_*.py', full[0])
        with mock.patch.object(verify, 'select_python', return_value='/python'), \
             mock.patch.object(verify.subprocess, 'run', return_value=subprocess.CompletedProcess([], 17)) as run:
            self.assertEqual(verify.main(['wifi-offline']), 17)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs['cwd'], verify.ROOT)
        self.assertEqual(run.call_args.kwargs['env']['PYTHONDONTWRITEBYTECODE'], '1')
