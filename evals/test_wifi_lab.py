"""Offline radio/lab regressions: no VM, sudo, real radio or credentials are used."""
import base64
import importlib.util
import json
import os
import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('wifi_lab_plugin', ROOT / 'plugins/aunda-parallels/__init__.py')
ap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ap)
mitm = ap._mitm
rt = mitm.runtime
MAC = '02:11:22:33:44:55'
CLIENT = '02:aa:bb:cc:dd:ee'


def config(**kwargs):
    return dict({'iface': 'wlan9', 'mode': 'lab_ap', 'bssid': MAC, 'ssid': 'Test-Lab',
                 'clients': [CLIENT], 'channel': 6, 'duration': 30,
                 'internet_access': False, 'security': 'open', 'psk_file': ''}, **kwargs)


class Context:
    def get_config(self, key, default=None):
        return {'wifi_iface': 'wlan9', 'mitm_iface': '', 'mitm_psk_file': ''}.get(key, default)


class PskContext:
    """Context with a configured mitm_psk_file for SAE lab tests."""
    def __init__(self, psk_file):
        self.psk_file = psk_file

    def get_config(self, key, default=None):
        return {'wifi_iface': 'wlan9', 'mitm_iface': '', 'mitm_psk_file': self.psk_file}.get(key, default)


class Plans(unittest.TestCase):
    def setUp(self):
        mitm._plans.clear()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.audit = mock.Mock()
        self.approve = mock.Mock(return_value=True)
        self.remote = mock.patch.object(mitm, '_remote', return_value={'ready': True, 'phy': 'phy9'})
        self.call = self.remote.start()
        self.addCleanup(self.remote.stop)
        self.api = {'_wifi_authorized': mock.Mock(return_value=(True, 'scoped')),
                    'ask_once': self.approve, '_audit': self.audit,
                    '_save_artifact': mock.Mock(), '_runs_on': lambda *a: 'Kali VM'}

    def request(self, args, session='test', ctx=None):
        return json.loads(mitm.handle(self.api, ctx or Context(), args, session))

    def plan(self, **kwargs):
        return self.request(dict({'action': 'plan', 'bssid': MAC, 'clients': [CLIENT],
                                  'security': 'open'}, **kwargs))

    def test_plan_is_read_only_and_start_approval_is_once_per_exact_plan(self):
        p = self.plan()
        self.assertIn('plan_id', p)
        self.approve.assert_not_called()
        self.assertEqual(self.call.call_args.args[2], 'preflight')
        self.call.return_value = {'state': 'starting', 'cleanup': 'pending'}
        result = self.request(p['start_args'])
        self.assertRegex(result['run_id'], '^[0-9a-f]{12}$')
        self.assertEqual(self.approve.call_count, 1)
        self.assertEqual(self.call.call_args.args[2], 'launch')
        self.assertIn('error', self.request(p['start_args']))
        self.assertEqual(self.approve.call_count, 1)

    def test_cannot_change_plan_bypass_approval_or_reuse_other_session(self):
        p = self.plan()
        self.assertIn('error', self.request(dict(p['start_args'], duration=600)))
        self.assertIn('error', self.request(p['start_args'], session='other'))
        self.approve.assert_not_called()
        self.approve.return_value = False
        self.assertTrue(self.request(p['start_args'])['denied'])
        self.assertFalse(any(x.args[2] == 'launch' for x in self.call.call_args_list))

    def test_expired_plan_cannot_start(self):
        p = self.plan()
        with mock.patch.object(mitm.time, 'time', return_value=time.time() + 901):
            self.assertIn('error', self.request(p['start_args']))
        self.approve.assert_not_called()

    def test_scope_revocation_and_dependency_failure_prevent_launch(self):
        self.call.return_value = {'ready': False, 'missing_dependencies': ['hostapd']}
        self.assertFalse(self.plan()['plan_created'])
        self.call.return_value = {'ready': True}
        p = self.plan()
        self.api['_wifi_authorized'].return_value = (False, 'revoked')
        self.assertIn('revoked', self.request(p['start_args'])['error'])
        self.approve.assert_not_called()

    def test_transport_loss_returns_run_id_and_does_not_relaunch(self):
        p = self.plan()
        self.call.side_effect = TimeoutError('lost response')
        r = self.request(p['start_args'])
        self.assertEqual(r['state'], 'launch_unknown')
        self.assertRegex(r['run_id'], '[0-9a-f]{12}')
        self.assertIn('error', self.request(p['start_args']))

    def test_dependency_disappearing_after_plan_is_reported_as_not_started(self):
        p = self.plan()
        self.call.return_value = {'ready': False, 'missing_dependencies': ['slirp4netns']}
        result = self.request(p['start_args'])
        self.assertEqual(result['state'], 'not_started')
        self.assertEqual(result['cleanup'], 'not_needed')

    def test_cleanup_actions_do_not_need_approval_or_existing_scope(self):
        self.api['_wifi_authorized'].return_value = (False, 'revoked')
        for action in ('status', 'cancel', 'recover'):
            self.call.return_value = {'state': 'interrupted', 'cleanup': 'required'}
            result = self.request({'action': action, 'run_id': 'abcdef123456'})
            self.assertEqual(result['cleanup'], 'required')
        self.approve.assert_not_called()

    def test_invalid_input_never_reaches_vm(self):
        for args in ({'clients': []}, {'clients': ['ff:ff:ff:ff:ff:ff']},
                     {'ssid': 'bad\ninterface=eth0'}, {'duration': 0},
                     {'channel': 15}, {'channel': 200}, {'channel': '36'},
                     {'security': 'wpa2'}, {'security': 'wpa3'},
                     {'internet_access': 'true'},
                     {'mode': 'evil_twin', 'ssid': ''}, {'psk_file': '/etc/shadow'},
                     {'downgrade_test': 'true'},
                     {'mode': 'lab_ap', 'security': 'wpa2', 'downgrade_test': True}):
            with self.subTest(args=args):
                self.assertIn('error', self.plan(**args))
        self.call.assert_not_called()

    def test_five_ghz_channels_are_valid_and_bands_are_derived(self):
        p = self.plan(channel=36)
        self.assertEqual(p['config']['band'], '5 GHz')
        self.assertEqual(rt.channel_frequency(36, '5 GHz'), 5180)
        self.assertEqual(rt.channel_frequency(165, '5 GHz'), 5825)
        self.assertEqual(rt.channel_frequency(14, '2.4 GHz'), 2484)
        self.assertEqual(rt.channel_frequency(6, '2.4 GHz'), 2437)
        self.assertIsNone(rt.channel_frequency(36, '2.4 GHz'))
        p = self.request(dict(p['start_args']))
        self.assertRegex(p['run_id'], '^[0-9a-f]{12}$')

    def test_downgrade_test_needs_evil_twin_with_weaker_security(self):
        psk = self.path / 'psk'
        psk.write_text('00:00:00:00:00:00 downgrade-fixture\n')
        psk.chmod(0o600)
        ctx = PskContext(str(psk))
        p = self.request(dict({'action': 'plan', 'bssid': MAC, 'clients': [CLIENT],
                               'mode': 'evil_twin', 'ssid': 'Ref-Net', 'security': 'wpa2',
                               'downgrade_test': True}), ctx=ctx)
        self.assertTrue(p['config']['downgrade_test'])
        self.assertTrue(any('Downgrade test' in x for x in p['effects']))
        for args in ({'mode': 'lab_ap', 'security': 'wpa2', 'downgrade_test': True},
                     {'mode': 'evil_twin', 'ssid': 'Ref-Net', 'security': 'sae', 'downgrade_test': True}):
            with self.subTest(args=args):
                result = self.request(dict({'action': 'plan', 'bssid': MAC, 'clients': [CLIENT]}, **args), ctx=ctx)
                self.assertIn('error', result)
        self.assertFalse(any(x.args[2] == 'launch' for x in self.call.call_args_list))

    def test_sae_lab_security_requires_configured_key_file(self):
        # mitm_psk_file is empty in Context, so sae must fail closed before the VM.
        self.assertIn('error', self.plan(security='sae'))
        psk = self.path / 'sae'
        psk.write_text('lab-passphrase\n')
        psk.chmod(0o600)
        p = self.request(dict({'action': 'plan', 'bssid': MAC, 'clients': [CLIENT],
                               'security': 'sae'}), ctx=PskContext(str(psk)))
        self.assertIn('plan_id', p)
        self.assertEqual(p['config']['security'], 'sae')
        self.assertTrue(any('WPA3-Personal lab' in x for x in p['effects']))
        # The secret never appears in the plan/config/plan_id surface.
        self.assertNotIn('lab-passphrase', json.dumps(p))

    def test_remote_payload_is_shell_quoted_and_contains_no_secret(self):
        api = {'_ssh_exec': mock.Mock(return_value=subprocess.CompletedProcess([], 0, '{"ready": true}', ''))}
        c = config(ssid="Lab ' $(touch /tmp/unwanted)")
        # Exercise transport directly without actually invoking the shell.
        result = self.remote.temp_original(api, Context(), 'preflight', c)
        self.assertTrue(result['ready'])
        words = shlex.split(api['_ssh_exec'].call_args.args[1])
        self.assertEqual(words[:4], ['sudo', '-n', 'python3', '-c'])
        self.assertEqual(json.loads(base64.b64decode(words[-1])), c)

    def test_missing_vm_address_does_not_attempt_ssh_to_an_empty_host(self):
        api = {'_ssh_target': lambda ctx: '', '_ssh_exec': mock.Mock()}
        with self.assertRaisesRegex(RuntimeError, 'Cannot determine Kali VM IP'):
            self.remote.temp_original(api, Context(), 'preflight', config())
        api['_ssh_exec'].assert_not_called()


class Runtime(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)

    def test_psk_is_private_and_never_embedded_in_generated_config(self):
        key = self.path / 'keys'
        key.write_text('00:00:00:00:00:00 test-only-fixture\n')
        key.chmod(0o600)
        c = config(security='wpa2', psk_file=str(key))
        rt.check_psk(c)
        self.assertNotIn('test-only-fixture', rt.hostapd_config(c, self.path))
        key.chmod(0o644)
        with self.assertRaises(ValueError):
            rt.check_psk(c)

    def write_sae(self, text):
        key = self.path / 'sae-keys'
        key.write_text(text)
        key.chmod(0o600)
        return key

    def test_sae_password_file_encoding_coverage_and_config(self):
        key = self.write_sae('lab-passphrase\n'
                             'client-pass|mac=' + CLIENT + '|id=sta1\n'
                             'wild-pass|mac=ff:ff:ff:ff:ff:ff\n')
        c = config(security='sae', psk_file=str(key))
        rows = rt._sae_rows(key, c['clients'])
        self.assertEqual(rows[0], ('lab-passphrase', None, None))
        self.assertEqual(rows[1], ('client-pass', CLIENT, 'sta1'))
        self.assertEqual(rows[2], ('wild-pass', 'ff:ff:ff:ff:ff:ff', None))
        rt.check_psk(c)  # mode 600 + covered clients
        text = rt.hostapd_config(c, self.path)
        self.assertIn('wpa_key_mgmt=SAE', text)
        self.assertIn('ieee80211w=2', text)
        self.assertIn('sae_password=lab-passphrase\n', text)
        self.assertIn('sae_password=client-pass|mac=' + CLIENT + '|id=sta1\n', text)
        self.assertIn('hw_mode=g', text)  # default channel 6 stays 2.4 GHz

    def test_sae_file_rejects_unknown_mac_bad_rows_and_uncovered_clients(self):
        # A row binding a password to a MAC outside the selected clients.
        key = self.write_sae('pw|mac=02:11:22:33:44:56\n')
        c = config(security='sae', psk_file=str(key))
        with self.assertRaisesRegex(ValueError, 'selected test clients'):
            rt.check_psk(c)
        # A row whose structure hostapd would not parse (pipe/control characters).
        key = self.write_sae('pw|mac=02:aa:bb:cc:dd:ee|id=a|b\n')
        with self.assertRaisesRegex(ValueError, 'Invalid SAE password line'):
            rt.check_psk(c)
        # Per-client rows that do not cover every selected client.
        key = self.write_sae('pw|mac=02:aa:bb:cc:dd:ee\n')
        c2 = config(security='sae', psk_file=str(key), clients=[CLIENT, '02:00:00:00:00:01'])
        with self.assertRaisesRegex(ValueError, 'does not cover'):
            rt.check_psk(c2)
        # Empty file and world-readable file.
        key = self.write_sae('# only comments\n')
        with self.assertRaisesRegex(ValueError, 'empty'):
            rt.check_psk(config(security='sae', psk_file=str(key)))
        key = self.write_sae('lab-passphrase\n')
        key.chmod(0o644)
        with self.assertRaises(ValueError):
            rt.check_psk(config(security='sae', psk_file=str(key)))

    def test_five_ghz_channel_derives_band_and_frequency(self):
        self.assertEqual(rt.validate(config(channel=36))['band'], '5 GHz')
        self.assertEqual(rt.validate(config(channel=149))['band'], '5 GHz')
        self.assertEqual(rt.validate(config(channel=6))['band'], '2.4 GHz')
        self.assertEqual(rt.validate(config(channel=14))['band'], '2.4 GHz')
        text = rt.hostapd_config(rt.validate(config(channel=36)), self.path)
        self.assertIn('hw_mode=a', text)
        self.assertIn('channel=36', text)
        for bad in (15, 200, 0, '36', 52.0):
            with self.subTest(channel=bad):
                with self.assertRaises(ValueError):
                    rt.validate(config(channel=bad))

    def test_downgrade_test_rules(self):
        c = rt.validate(config(mode='evil_twin', ssid='Ref-Net', security='wpa2',
                               psk_file=str(self.path / 'psk'), downgrade_test=True))
        self.assertTrue(c['downgrade_test'])
        self.assertTrue(rt.validate(config(mode='evil_twin', ssid='Ref-Net',
                                           security='open', downgrade_test=True))['downgrade_test'])
        for kwargs in ({'mode': 'lab_ap', 'security': 'wpa2'},
                       {'mode': 'evil_twin', 'ssid': 'Ref-Net', 'security': 'sae'},
                       {'mode': 'evil_twin', 'ssid': 'Ref-Net', 'security': 'wpa2',
                        'downgrade_test': 'yes'}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    rt.validate(config(**kwargs))
        # Default remains off for ordinary lab plans.
        self.assertFalse(rt.validate(config())['downgrade_test'])

    def test_config_is_station_scoped_and_ssid_cannot_inject_settings(self):
        c = config(ssid='Lab=01')
        text = rt.hostapd_config(c, self.path)
        self.assertIn('ssid2=' + c['ssid'].encode().hex(), text)
        self.assertIn('macaddr_acl=1', text)
        self.assertIn('ap_isolate=1', text)
        self.assertIn('dhcp-ignore=tag:!allowed', rt.dnsmasq_config(c, self.path))
        self.assertNotIn('server=', rt.dnsmasq_config(c, self.path))

    def test_firewall_is_namespace_only_and_relay_is_explicit(self):
        isolated = rt.firewall_config(config())
        self.assertNotIn('masquerade', isolated)
        relay = rt.firewall_config(config(internet_access=True))
        self.assertIn('masquerade', relay)
        self.assertIn('192.168.0.0/16', relay)
        self.assertIn('counter accept', relay)
        self.assertNotIn('flush ruleset', relay)
        self.assertNotIn('redirect', relay)

    def test_missing_dependencies_are_reported_without_touching_radio(self):
        with mock.patch.object(rt.shutil, 'which', return_value=None), mock.patch.object(rt, 'command') as cmd:
            result = rt.preflight(config(internet_access=True))
        self.assertFalse(result['ready'])
        self.assertIn('slirp4netns', result['missing_dependencies'])
        cmd.assert_not_called()

    def test_phy_lock_excludes_second_job(self):
        account = mock.Mock(pw_dir=str(self.path))
        with mock.patch.object(rt.pwd, 'getpwuid', return_value=account):
            fd = rt.lock_phy('phy9')
            try:
                with self.assertRaisesRegex(RuntimeError, 'radio_busy'):
                    rt.lock_phy('phy9')
            finally:
                os.close(fd)
            os.close(rt.lock_phy('phy9'))

    def test_stale_pid_is_not_signaled(self):
        with mock.patch.object(rt, 'identity', return_value='new-start'):
            self.assertFalse(rt.alive({'pid': 1234, 'start': 'old-start'}))

    def lab(self):
        c = config(run_id='abcdef123456')
        snapshot = {'address': MAC, 'flags': ['BROADCAST'], 'addr_info': [], 'mtu': 1500}
        state = {'state': 'starting', 'run_id': c['run_id'], 'uid': rt.operator_uid(),
                 'phy': 'phy9', 'snapshot': snapshot, 'config': c, 'radio_changed': True}
        return rt.Lab(c, self.path, state)

    def test_service_failure_always_calls_cleanup_and_releases_lock(self):
        lab = self.lab()
        fd = os.open(self.path / 'lock', os.O_CREAT | os.O_RDWR, 0o600)
        with mock.patch.object(rt, 'lock_phy', return_value=fd), mock.patch.object(rt, 'identity', return_value='test'), \
                mock.patch.object(rt.signal, 'signal'), mock.patch.object(lab, 'setup', side_effect=RuntimeError('AP failed')), \
                mock.patch.object(lab, 'cleanup', return_value=True) as cleanup:
            lab.run()
        cleanup.assert_called_once()
        self.assertEqual(lab.state['state'], 'failed')
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_losing_phy_lock_does_not_run_setup_or_reset_another_job(self):
        lab = self.lab()
        lab.state['radio_changed'] = False
        with mock.patch.object(rt, 'lock_phy', side_effect=RuntimeError('radio_busy')), \
                mock.patch.object(rt, 'identity', return_value='test'), \
                mock.patch.object(lab, 'setup') as setup, mock.patch.object(lab, 'cleanup') as cleanup:
            lab.run()
        setup.assert_not_called()
        cleanup.assert_not_called()
        self.assertEqual(lab.state['state'], 'failed')
        self.assertEqual(lab.state['cleanup'], 'not_needed')

    def test_budget_expiry_and_cancel_always_cleanup(self):
        for failure, expected in ((TimeoutError(), 'finished'), (InterruptedError(), 'canceled')):
            with self.subTest(expected=expected):
                lab = self.lab()
                fd = os.open(self.path / 'lock', os.O_CREAT | os.O_RDWR, 0o600)
                with mock.patch.object(rt, 'lock_phy', return_value=fd), mock.patch.object(rt, 'identity', return_value='test'), \
                        mock.patch.object(rt.signal, 'signal'), mock.patch.object(lab, 'setup', side_effect=failure), \
                        mock.patch.object(lab, 'cleanup') as cleanup:
                    lab.run()
                self.assertEqual(lab.state['state'], expected)
                cleanup.assert_called_once()

    def test_failed_restore_is_reported_instead_of_claiming_success(self):
        lab = self.lab()
        with mock.patch.object(rt, 'command', side_effect=RuntimeError('adapter unplugged')):
            self.assertFalse(lab.cleanup())
        self.assertEqual(lab.state['cleanup'], 'failed')
        self.assertIn('interface_restore_failed', lab.state['cleanup_errors'])

    def test_failed_preflight_or_early_setup_does_not_reset_untouched_adapter(self):
        lab = self.lab()
        lab.state['radio_changed'] = False
        with mock.patch.object(rt, 'command') as cmd:
            self.assertTrue(lab.cleanup())
        cmd.assert_not_called()

    def test_restore_never_resets_a_replacement_adapter(self):
        lab = self.lab()
        with mock.patch.object(rt, 'phy_for', return_value='phy10'), mock.patch.object(rt, 'command') as cmd:
            self.assertFalse(lab.cleanup())
        cmd.assert_not_called()
        self.assertEqual(lab.state['cleanup'], 'failed')

    def test_namespace_setup_and_restore_leave_vm_routes_and_firewall_alone(self):
        lab = self.lab()
        lab.c['internet_access'] = True
        lab.state['original_ipv6_disabled'] = '0'
        calls = []
        snapshot = lab.state['snapshot']

        def cmd(argv, **kwargs):
            calls.append(argv)
            if argv[:3] == ['ip', '-j', 'address']:
                output = json.dumps([snapshot])
            elif argv[:2] == ['iw', 'dev']:
                output = 'Interface wlan9\n\ttype managed\n'
            else:
                output = ''
            return subprocess.CompletedProcess(argv, 0, output, '')

        def spawn(argv, label, namespaced=True):
            calls.append((['ip', 'netns', 'exec', lab.namespace] if namespaced else []) + argv)
            child = mock.Mock(pid=987654321)
            child.poll.return_value = None
            lab.children.append(child)
            if label == 'hostapd':
                (lab.path / 'hostapd.log').write_text('AP-ENABLED\n')
            return child

        original_exists = Path.exists
        def exists(path):
            if str(path) == '/run/netns/' + lab.namespace:
                return bool(lab.state.get('namespace'))
            return original_exists(path)

        with mock.patch.object(rt, 'command', side_effect=cmd), mock.patch.object(lab, 'spawn', side_effect=spawn), \
                mock.patch.object(Path, 'exists', exists), mock.patch.object(rt, 'phy_for', return_value='phy9'), \
                mock.patch.object(rt, 'ipv6_setting') as ipv6:
            lab.setup()
            self.assertEqual(lab.state['state'], 'running')
            self.assertTrue(lab.cleanup())
            ipv6.assert_called_once_with('wlan9', '0')
        self.assertEqual(lab.state['cleanup'], 'ok')
        self.assertIn(['iw', 'phy', 'phy9', 'set', 'netns', 'name', lab.namespace], calls)
        self.assertIn(['ip', 'netns', 'delete', lab.namespace], calls)
        # Every firewall/sysctl mutation occurs inside the job namespace.
        self.assertFalse(any(x[0] in ('nft', 'sysctl', 'iptables') for x in calls))
        self.assertFalse(any(x[:3] == ['ip', 'route', 'add'] for x in calls))
        uplink = next(x for x in calls if x[0] == 'slirp4netns')
        self.assertIn('--disable-host-loopback', uplink)

    def test_register_exposes_new_tool_and_polling_does_not_require_bssid(self):
        ctx = mock.Mock()
        ap.register(ctx)
        tools = {call.kwargs['name']: call.kwargs['schema'] for call in ctx.register_tool.call_args_list}
        self.assertIn('wifi_mitm', tools)
        self.assertNotIn('bssid', tools['wifi_capture']['parameters'].get('required', []))

    def test_client_counters_are_not_reported_as_tls_interception(self):
        lab = self.lab()
        def ns(*argv, **kwargs):
            text = ('Station ' + CLIENT + ' (on wlan9)\nStation 02:00:00:00:00:99 (on wlan9)'
                    if argv[0] == 'iw' else json.dumps({'nftables': [{'rule': {'expr': [{'counter': {'bytes': 123, 'packets': 2}}]}}]}))
            return subprocess.CompletedProcess([], 0, text, '')
        with mock.patch.object(lab, 'ns', side_effect=ns):
            lab.sample()
        self.assertEqual(lab.state['associated_clients'], [CLIENT])
        self.assertEqual(lab.state['forwarded_bytes'], 123)
        self.assertEqual(lab.state['tls_verification'], 'not_measured')


class PmkidShell(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.bin = self.path / 'bin'
        self.bin.mkdir()
        fake = '''#!/usr/bin/env python3
import os, pathlib, subprocess, sys
name=pathlib.Path(sys.argv[0]).name
a=sys.argv[1:]
root=pathlib.Path(os.environ['AUNDA_TEST_ROOT'])
if name=='hcxdumptool':
    if a and a[0] in ('-h','--help'):
        print('--bpfc --bpf --m2max --associationmax --proberesponsetx' + ('' if os.environ.get('AUNDA_TEST_UNSUPPORTED') else ' --disable_disassociation'))
    elif a and a[0]=='--version': print('test-backend')
    elif a and a[0].startswith('--bpfc='):
        if os.environ.get('AUNDA_TEST_FILTER_FAIL'): sys.exit(1)
        print('compiled-filter')
    else:
        (root/'launched').write_text(' '.join(a))
        pathlib.Path(a[a.index('-w')+1]).write_text('fake-capture')
elif name=='hcxpcapngtool': pathlib.Path(a[a.index('-o')+1]).write_text('WPA*01*fixture')
elif name=='iw':
    if a[-1]=='info': print('Interface wlan9\\n\\ttype managed')
    elif a[-1]=='link' and os.environ.get('AUNDA_TEST_CONNECTED'): print('Connected to 02:00:00:00:00:01')
    else: print('Not connected.')
elif name=='readlink': print('/test/phy9')
elif name=='sudo':
    (root/'sudo-called').write_text(' '.join(a))
    sys.exit(subprocess.call(a[1:] if a[0]=='-n' else a))
elif name=='timeout':
    # Existing wrapper is timeout -k KILL DURATION command ...
    sys.exit(subprocess.call(a[3:]))
'''
        for name in ('hcxdumptool', 'hcxpcapngtool', 'iw', 'ip', 'sudo', 'timeout', 'readlink', 'flock'):
            p = self.bin / name
            p.write_text(fake)
            p.chmod(0o755)

    def run_capture(self, guarded=False, **extra):
        env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ['PATH'], AUNDA_TEST_ROOT=str(self.path), **extra)
        script = ap._pmkid_script('wlan9', MAC, 6, str(self.path / 'cap'), 15)
        if guarded:
            script = ap._guard_radio_script(script).replace('$HOME/.aunda/radio-locks', str(self.path / 'locks'))
        return subprocess.run(['bash', '-c', script], env=env, text=True, capture_output=True)

    def test_failed_target_filter_never_starts_backend(self):
        result = self.run_capture(AUNDA_TEST_FILTER_FAIL='1')
        self.assertIn('ERROR=target_filter_failed', result.stdout)
        self.assertFalse((self.path / 'launched').exists())

    def test_unsupported_backend_never_starts_capture(self):
        result = self.run_capture(AUNDA_TEST_UNSUPPORTED='1')
        self.assertIn('ERROR=unsupported_backend', result.stdout)
        self.assertFalse((self.path / 'launched').exists())

    def test_backend_runs_with_filter_and_pmkid_only_controls(self):
        result = self.run_capture()
        self.assertEqual(result.returncode, 0, result.stderr)
        launched = (self.path / 'launched').read_text()
        self.assertIn('--disable_disassociation', launched)
        self.assertIn('--m2max=0', launched)
        self.assertIn('--proberesponsetx=0', launched)
        self.assertIn('--associationmax=1', launched)
        self.assertIn('--bpf=', launched)
        self.assertIn('PMKID=yes', result.stdout)

    def test_connected_adapter_is_rejected_without_reset_or_capture(self):
        result = self.run_capture(guarded=True, AUNDA_TEST_CONNECTED='1')
        self.assertIn('ERROR=adapter_connected', result.stdout)
        self.assertIn('CLEANUP=not_needed', result.stdout)
        self.assertFalse((self.path / 'launched').exists())
        self.assertFalse((self.path / 'sudo-called').exists())

    def test_guarded_capture_executes_restore_on_exit(self):
        result = self.run_capture(guarded=True)
        self.assertIn('PMKID=yes', result.stdout)
        self.assertIn('CLEANUP=ok', result.stdout)

    def test_finish_marker_waits_for_exit_cleanup(self):
        out = str(self.path / 'job')
        # Execute the generated job body synchronously, without its detach wrapper.
        launch = ap._cap_launch_script(out, "trap 'echo CLEANUP=ok' EXIT\necho HASH22000=no\nexit 1")
        body = launch.split("<<'AUNDA_CAP_EOF'\n", 1)[1].split('\nAUNDA_CAP_EOF', 1)[0]
        result = subprocess.run(['bash', '-c', body], text=True, capture_output=True)
        self.assertLess(result.stdout.index('CLEANUP=ok'), result.stdout.index('__CAP_DONE__'))

    def test_all_guarded_radio_scripts_are_valid_shell(self):
        scripts = [ap._pmkid_script('wlan9', MAC, 6, '/tmp/unused', 15),
                   ap._capture_script('wlan9', MAC, 6, '/tmp/unused', 15, False, ''),
                   ap._scan_script('wlan9', '/tmp/unused', 15)]
        for script in scripts:
            guarded = ap._guard_radio_script(script)
            result = subprocess.run(['bash', '-n'], input=guarded, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('flock -n 9', guarded)
            self.assertIn('trap radio_cleanup EXIT', guarded)


if __name__ == '__main__':
    unittest.main()
