"""Synthetic rogue-RADIUS (wifi_radius) regression cases. No radio, VM, SSH, hostapd-wpe or
real credentials are used: the VM transport is mocked, eap_user/check_eap_user run on temp
files, and the hostapd-wpe log fixtures are synthetic MSCHAPv2 blocks."""
import base64
import importlib.util
import json
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN = Path(__file__).resolve().parents[1] / 'plugins/aunda-parallels'


def _load(name, alias):
    spec = importlib.util.spec_from_file_location(alias, PLUGIN / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    return module


radius = _load('wifi_radius', 'wifi_radius_eval')
runner = _load('wifi_radius_runner', 'wifi_radius_runner_eval')

MAC = '58:d3:12:ad:4d:2a'
# Synthetic MSCHAPv2 pair: 24-byte response (48 hex), 8-byte challenge (16 hex).
CHAL_HEX = 'a1b2c3d4e5f6a7b8'
RESP_HEX = ''.join(f'{i:02x}' for i in range(24))
CHAL_COLON = ':'.join(CHAL_HEX[i:i + 2] for i in range(0, 16, 2))
RESP_COLON = ':'.join(RESP_HEX[i:i + 2] for i in range(0, 48, 2))
FIELD_BLOCK = (f'eap-ttls/mschapv2: 12345\n'
               f'\tusername:\tr4ulcl\n'
               f'\tchallenge:\t{CHAL_COLON}\n'
               f'\tresponse:\t{RESP_COLON}\n')


class RadiusContext:
    def get_config(self, key, default=None):
        return {'radius_iface': 'wlan9', 'wifi_iface': 'wlan0',
                'radius_eap_user_file': '/etc/hostapd-wpe/eap_user'}.get(key, default)


class RadiusPlans(unittest.TestCase):
    """Gating: plan is read-only, start needs one human approval per immutable plan."""

    def setUp(self):
        radius._plans.clear()
        self.addCleanup(radius._plans.clear)
        self.audit = mock.Mock()
        self.approve = mock.Mock(return_value=True)
        self.remote = mock.patch.object(radius, '_remote',
                                        return_value={'ready': True, 'phy': 'phy9'})
        self.call = self.remote.start()
        self.addCleanup(self.remote.stop)
        self.api = {'_wifi_authorized': mock.Mock(return_value=(True, 'scoped')),
                    'ask_once': self.approve, '_audit': self.audit,
                    '_save_artifact': mock.Mock(), '_runs_on': lambda *a: 'Kali VM',
                    '_ssh_exec': mock.Mock()}

    def request(self, args, session='test', ctx=None):
        return json.loads(radius.handle(self.api, ctx or RadiusContext(), args, session))

    def plan(self, **kwargs):
        return self.request(dict({'action': 'plan', 'bssid': MAC}, **kwargs))

    def events(self):
        return [x.args[1].get('event') for x in self.audit.call_args_list]

    # ---- plan / start gating ----

    def test_plan_is_read_only_and_start_approval_is_once_per_exact_plan(self):
        p = self.plan()
        self.assertIn('plan_id', p)
        self.approve.assert_not_called()
        self.assertEqual(self.call.call_args.args[2], 'preflight')
        self.call.return_value = {'state': 'starting', 'cleanup': 'pending'}
        result = self.request(p['start_args'])
        self.assertRegex(result['run_id'], '^[0-9a-f]{12}$')
        self.assertEqual(result['runs_on'], 'Kali VM')
        self.assertEqual(self.approve.call_count, 1)
        self.assertEqual(self.call.call_args.args[2], 'launch')
        self.assertIn('error', self.request(p['start_args']))  # plan consumed, never replayed
        self.assertEqual(self.approve.call_count, 1)

    def test_plan_config_defaults_and_iface_fallback(self):
        c = self.plan()['config']
        self.assertEqual(c['iface'], 'wlan9')
        self.assertEqual(c['bssid'], MAC)
        self.assertEqual(c['ssid'], 'Aunda-RADIUS')
        self.assertEqual(c['channel'], 6)
        self.assertEqual(c['duration'], 120)
        self.assertEqual(c['eap_user_file'], '/etc/hostapd-wpe/eap_user')

    def test_cannot_change_plan_bypass_approval_or_reuse_other_session(self):
        p = self.plan()
        self.assertIn('error', self.request(dict(p['start_args'], duration=600)))
        self.assertIn('error', self.request(p['start_args'], session='other'))
        self.approve.assert_not_called()
        self.approve.return_value = False
        self.assertTrue(self.request(p['start_args'])['denied'])
        self.assertIn('wifi_radius_denied', self.events())
        self.assertFalse(any(x.args[2] == 'launch' for x in self.call.call_args_list))

    def test_expired_plan_cannot_start(self):
        p = self.plan()
        with mock.patch.object(radius.time, 'time', return_value=time.time() + 901):
            self.assertIn('error', self.request(p['start_args']))
        self.approve.assert_not_called()

    def test_plan_cap_rejects_overflow(self):
        base = time.time()
        radius._plans.update({f'{i:032x}': {'config': {}, 'digest': 'x', 'session': 's',
                                            'created': base} for i in range(128)})
        result = self.plan()
        self.assertIn('Too many pending radius plans', result.get('error', ''))
        self.assertEqual(len(radius._plans), 128)

    def test_unknown_plan_fields_rejected_before_vm(self):
        result = self.request({'action': 'plan', 'bssid': MAC, 'bogus': 1})
        self.assertIn('Unknown plan fields: bogus', result['error'])
        self.call.assert_not_called()

    def test_start_accepts_only_the_immutable_plan_id(self):
        p = self.plan()
        self.assertIn('error', self.request(dict(p['start_args'], bssid=MAC)))
        self.approve.assert_not_called()

    def test_scope_revocation_and_dependency_failure_prevent_launch(self):
        self.call.return_value = {'ready': False, 'missing_dependencies': ['hostapd-wpe']}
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
        self.assertIn('error', r)
        self.assertIn('error', self.request(p['start_args']))  # plan consumed
        self.assertEqual(self.approve.call_count, 1)

    def test_cleanup_actions_do_not_need_approval_or_existing_scope(self):
        self.api['_wifi_authorized'].return_value = (False, 'revoked')
        for action in ('status', 'cancel', 'recover'):
            self.call.return_value = {'state': 'interrupted', 'cleanup': 'required'}
            result = self.request({'action': action, 'run_id': 'abcdef123456'})
            self.assertEqual(result['cleanup'], 'required')
            self.assertIn('wifi_radius_' + action, self.events())
        self.approve.assert_not_called()

    def test_run_id_actions_validate_shape_and_reject_extra_fields(self):
        for action in ('status', 'cancel', 'recover', 'hashes'):
            with self.subTest(action=action):
                self.assertIn('error', self.request({'action': action}))
                self.assertIn('error', self.request({'action': action, 'run_id': 'zz'}))
                self.assertIn('error', self.request({'action': action, 'run_id': 'abcdef123456',
                                                     'bssid': MAC}))
        self.call.assert_not_called()

    # ---- hashes action (bounded log tail → hashcat -m 5500 lines) ----

    def test_hashes_reads_bounded_tail_and_reports(self):
        log = FIELD_BLOCK + (f'eap-ttls/mschapv2: 12346\n'
                             f'\tusername:\tbob\n'
                             f'\tchallenge:\t{CHAL_COLON}\n'
                             f'\tresponse:\t{RESP_COLON}\n')
        captured = {}

        def fake_exec(ctx, cmd, timeout):
            captured['cmd'], captured['timeout'] = cmd, timeout
            return SimpleNamespace(stdout=log, returncode=0)

        self.api['_ssh_exec'] = fake_exec
        result = self.request({'action': 'hashes', 'run_id': 'abcdef123456'})
        self.assertEqual(captured['cmd'],
                         'cat /run/aunda-wifi-radius/abcdef123456/hostapd-wpe.log 2>/dev/null | tail -c 262144')
        self.assertEqual(captured['timeout'], 30)
        self.assertEqual(result['count'], 2)
        self.assertEqual(len(result['hashes']), 2)
        self.assertIn(f'r4ulcl::::{RESP_HEX}:{CHAL_HEX}', result['hashes'])
        self.assertIn('hashcat -m 5500', result['hashcat'])
        self.assertIn('wifi_radius_hashes', self.events())

    def test_hashes_reports_plaintext_count_and_missing_log(self):
        log = ('eap-ttls/pap: 1\n'
               '\tusername:\talice\n'
               '\tpassword:\ts3cret\n')
        self.api['_ssh_exec'] = lambda ctx, cmd, timeout: SimpleNamespace(stdout=log, returncode=0)
        result = self.request({'action': 'hashes', 'run_id': 'abcdef123456'})
        self.assertEqual(result['count'], 0)
        self.assertEqual(result['plaintext'], 1)
        self.assertEqual(result['hashes'], [])
        # Missing log: cat fails silently, tail emits nothing → zero records, no crash.
        self.api['_ssh_exec'] = lambda ctx, cmd, timeout: SimpleNamespace(stdout='', returncode=0)
        self.assertEqual(self.request({'action': 'hashes', 'run_id': 'abcdef123456'})['count'], 0)


class ParseLog(unittest.TestCase):
    def test_field_block_produces_hash_5500_record(self):
        records, plaintexts = radius.parse_log(FIELD_BLOCK)
        self.assertEqual(len(records), 1)
        r = records[0]
        self.assertEqual(r['username'], 'r4ulcl')
        self.assertEqual(r['response'], RESP_HEX)
        self.assertEqual(r['challenge'], CHAL_HEX)
        self.assertEqual(r['hash_5500'], f'r4ulcl::::{RESP_HEX}:{CHAL_HEX}')
        self.assertEqual(plaintexts, [])

    def test_colon_joined_hex_is_normalized(self):
        records, _ = radius.parse_log(FIELD_BLOCK)
        self.assertNotIn(':', records[0]['response'])
        self.assertEqual(records[0]['response'], RESP_HEX)
        self.assertEqual(records[0]['challenge'], CHAL_HEX)

    def test_outer_mschapv2_header_also_recorded(self):
        log = (f'mschapv2: 1\n'
               f'\tusername:\tcarol\n'
               f'\tchallenge:\t{CHAL_COLON}\n'
               f'\tresponse:\t{RESP_COLON}\n')
        records, _ = radius.parse_log(log)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['username'], 'carol')

    def test_ready_made_hashcat_line_six_fields(self):
        log = (f'eap-ttls/mschapv2: 1\n'
               f'\thashcat NETNTLM:\tr4ulcl::::{RESP_HEX}:{CHAL_HEX}\n')
        records, _ = radius.parse_log(log)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['username'], 'r4ulcl')
        self.assertEqual(records[0]['response'], RESP_HEX)
        self.assertEqual(records[0]['challenge'], CHAL_HEX)
        self.assertEqual(records[0]['hash_5500'], f'r4ulcl::::{RESP_HEX}:{CHAL_HEX}')

    def test_hashcat_line_and_field_block_dedup_to_one_record(self):
        log = FIELD_BLOCK + f'\thashcat NETNTLM:\tr4ulcl::::{RESP_HEX}:{CHAL_HEX}\n'
        records, _ = radius.parse_log(log)
        self.assertEqual(len(records), 1)

    def test_five_field_hashcat_variant_tolerated(self):
        log = (f'eap-ttls/mschapv2: 1\n'
               f'\thashcat NETNTLM:\tu:::{RESP_HEX}:{CHAL_HEX}\n')
        records, _ = radius.parse_log(log)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['username'], 'u')
        self.assertEqual(records[0]['response'], RESP_HEX)
        self.assertEqual(records[0]['challenge'], CHAL_HEX)

    def test_wrong_field_count_hashcat_line_ignored(self):
        log = (f'eap-ttls/mschapv2: 1\n'
               f'\thashcat NETNTLM:\tu::::{RESP_HEX}:{CHAL_HEX}:extra\n')
        records, _ = radius.parse_log(log)
        self.assertEqual(records, [])

    def test_duplicate_blocks_dedup(self):
        records, _ = radius.parse_log(FIELD_BLOCK * 2)
        self.assertEqual(len(records), 1)

    def test_pap_plaintext_captured_with_username_never_hashed(self):
        log = ('eap-ttls/pap: 1\n'
               '\tusername:\talice\n'
               '\tpassword:\ts3cret\n')
        records, plaintexts = radius.parse_log(log)
        self.assertEqual(records, [])
        self.assertEqual(plaintexts, [{'username': 'alice', 'password': 's3cret'}])

    def test_non_mschapv2_types_ignored(self):
        for typ in ('eap-ttls/mschap', 'eap-ttls/chap'):
            with self.subTest(typ=typ):
                log = (f'{typ}: 1\n'
                       f'\tusername:\tbob\n'
                       f'\tchallenge:\t{CHAL_COLON}\n'
                       f'\tresponse:\t{RESP_COLON}\n')
                records, plaintexts = radius.parse_log(log)
                self.assertEqual(records, [])
                self.assertEqual(plaintexts, [])

    def test_invalid_lengths_skipped(self):
        short_resp = ':'.join(f'{i:02x}' for i in range(23))   # 23-byte response
        log = (f'eap-ttls/mschapv2: 1\n'
               f'\tusername:\tbob\n'
               f'\tchallenge:\t{CHAL_COLON}\n'
               f'\tresponse:\t{short_resp}\n')
        self.assertEqual(radius.parse_log(log)[0], [])
        short_chal = ':'.join(f'{i:02x}' for i in range(7))    # 7-byte challenge
        log = (f'eap-ttls/mschapv2: 1\n'
               f'\tusername:\tbob\n'
               f'\tchallenge:\t{short_chal}\n'
               f'\tresponse:\t{RESP_COLON}\n')
        self.assertEqual(radius.parse_log(log)[0], [])

    def test_jtr_line_adds_no_record(self):
        log = (f'eap-ttls/mschapv2: 1\n'
               f'\tusername:\tbob\n'
               f'\tchallenge:\t{CHAL_COLON}\n'
               f'\tresponse:\t{RESP_COLON}\n'
               f'\tjtr NETNTLM:\t\tbob:$NETNTLM${CHAL_HEX}${RESP_HEX}\n')
        records, _ = radius.parse_log(log)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['hash_5500'], f'bob::::{RESP_HEX}:{CHAL_HEX}')

    def test_to_hashcat_dedups_and_filters_invalid(self):
        records = [
            {'username': 'a', 'response': RESP_HEX, 'challenge': CHAL_HEX,
             'hash_5500': f'a::::{RESP_HEX}:{CHAL_HEX}'},
            {'username': 'a', 'response': RESP_HEX, 'challenge': CHAL_HEX,
             'hash_5500': f'a::::{RESP_HEX}:{CHAL_HEX}'},
            {'username': 'b', 'response': 'zz', 'challenge': CHAL_HEX,
             'hash_5500': 'b::::zz:' + CHAL_HEX},
        ]
        self.assertEqual(radius._to_hashcat(records), [f'a::::{RESP_HEX}:{CHAL_HEX}'])


class RemoteTransport(unittest.TestCase):
    """_remote builds the sudo bootstrapped runner command and decodes its JSON reply."""

    def api_with(self, stdout='{"ready": true}', returncode=0, target='root@vm'):
        captured = {}

        def fake_exec(ctx, cmd, timeout):
            captured['cmd'], captured['timeout'] = cmd, timeout
            return SimpleNamespace(stdout=stdout, returncode=returncode)

        return {'_ssh_target': lambda ctx: target, '_ssh_exec': fake_exec}, captured

    def test_no_ssh_target_reports_clear_error(self):
        api = {'_ssh_target': lambda ctx: '', '_ssh_exec': mock.Mock()}
        with self.assertRaises(RuntimeError) as cm:
            radius._remote(api, None, 'preflight', {})
        self.assertIn('Cannot determine Kali VM IP', str(cm.exception))
        api['_ssh_exec'].assert_not_called()

    def test_sudo_command_shape_and_base64_payload_for_preflight(self):
        api, captured = self.api_with()
        data = radius._remote(api, None, 'preflight', {'bssid': MAC})
        tokens = shlex.split(captured['cmd'])
        self.assertEqual(tokens[:4], ['sudo', '-n', 'python3', '-c'])
        self.assertIn('wifi_radius_runner', tokens[4])
        self.assertEqual(tokens[5], 'preflight')
        self.assertEqual(json.loads(base64.b64decode(tokens[6])), {'bssid': MAC})
        self.assertEqual(captured['timeout'], 45)
        self.assertEqual(data, {'ready': True})

    def test_launch_also_uses_base64_payload_and_45s(self):
        api, captured = self.api_with(stdout='{"state": "starting"}')
        radius._remote(api, None, 'launch', {'run_id': 'abcdef123456'})
        tokens = shlex.split(captured['cmd'])
        self.assertEqual(tokens[5], 'launch')
        self.assertEqual(json.loads(base64.b64decode(tokens[6])), {'run_id': 'abcdef123456'})
        self.assertEqual(captured['timeout'], 45)

    def test_status_uses_plain_run_id_and_30s(self):
        api, captured = self.api_with(stdout='{"state": "running"}')
        radius._remote(api, None, 'status', 'abcdef123456')
        tokens = shlex.split(captured['cmd'])
        self.assertEqual(tokens[5], 'status')
        self.assertEqual(tokens[6], 'abcdef123456')
        self.assertEqual(captured['timeout'], 30)

    def test_non_json_stdout_reports_runner_unavailable(self):
        api, _ = self.api_with(stdout='sudo: a password is required', returncode=1)
        with self.assertRaises(RuntimeError) as cm:
            radius._remote(api, None, 'status', 'abcdef123456')
        self.assertIn('VM radius runner unavailable', str(cm.exception))

    def test_non_dict_json_reports_invalid_response(self):
        api, _ = self.api_with(stdout='[1, 2]')
        with self.assertRaises(RuntimeError) as cm:
            radius._remote(api, None, 'status', 'abcdef123456')
        self.assertIn('Invalid VM radius response', str(cm.exception))

    def test_nonzero_exit_adds_generic_error(self):
        api, _ = self.api_with(stdout='{"state": "x"}', returncode=1)
        data = radius._remote(api, None, 'status', 'abcdef123456')
        self.assertEqual(data['error'], 'VM radius runner failed')

    def test_nonzero_exit_keeps_existing_error(self):
        api, _ = self.api_with(stdout='{"error": "boom"}', returncode=1)
        data = radius._remote(api, None, 'status', 'abcdef123456')
        self.assertEqual(data['error'], 'boom')


class RunnerValidate(unittest.TestCase):
    VALID = {'iface': 'wlan9', 'bssid': MAC, 'ssid': 'Test-AP', 'channel': 36,
             'duration': 120, 'eap_user_file': '/etc/hostapd-wpe/eap_user',
             'run_id': 'abcdef123456'}

    def good(self, **overrides):
        return runner.validate(dict(self.VALID, **overrides))

    def test_accepts_good_config(self):
        self.assertEqual(self.good()['run_id'], 'abcdef123456')
        # run_id absent at plan time is fine (the runner adds it at launch)
        cfg = {k: v for k, v in self.VALID.items() if k != 'run_id'}
        self.assertNotIn('run_id', runner.validate(cfg))

    def test_rejects_bad_channel(self):
        for channel in (90, 15, 0, -1, 166, '36', 52.0, True):
            with self.subTest(channel=channel):
                with self.assertRaises(ValueError):
                    runner.validate(dict(self.VALID, channel=channel))

    def test_accepts_24_and_5ghz_channels(self):
        for channel in (1, 6, 14, 36, 48, 100, 149, 165):
            runner.validate(dict(self.VALID, channel=channel))

    def test_rejects_bad_duration(self):
        for duration in (14, 601, 0, -5, '120', 60.0):
            with self.subTest(duration=duration):
                with self.assertRaises(ValueError):
                    runner.validate(dict(self.VALID, duration=duration))

    def test_accepts_duration_bounds(self):
        for duration in (15, 600):
            runner.validate(dict(self.VALID, duration=duration))

    def test_rejects_bad_iface(self):
        for iface in ('wlan 9', '', 'eth0\n', 'x' * 20, '9wlan', 'wlan9;id'):
            with self.subTest(iface=iface):
                with self.assertRaises(ValueError):
                    runner.validate(dict(self.VALID, iface=iface))

    def test_rejects_bad_bssid(self):
        for bssid in ('ff:ff:ff:ff:ff:ff', '00:00:00:00:00:00', '58:d3:12:ad:4d:2',
                      'zz:d3:12:ad:4d:2a', '', None, '58-D3-12-AD-4D-2A'):
            with self.subTest(bssid=bssid):
                with self.assertRaises(ValueError):
                    runner.validate(dict(self.VALID, bssid=bssid))

    def test_rejects_bad_ssid(self):
        for ssid in ('', 'x' * 33, 'a\nb', 'a\x7fb', None, 123):
            with self.subTest(ssid=ssid):
                with self.assertRaises(ValueError):
                    runner.validate(dict(self.VALID, ssid=ssid))

    def test_accepts_ssid_bounds(self):
        runner.validate(dict(self.VALID, ssid='x'))
        runner.validate(dict(self.VALID, ssid='x' * 32))

    def test_rejects_bad_eap_user_file(self):
        for path in ('relative/eap_user', '/etc/pass\n', '/etc/eap\r', '', None):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    runner.validate(dict(self.VALID, eap_user_file=path))

    def test_rejects_bad_run_id(self):
        for rid in ('ABC', 'abcdef12345', 'abcdef1234567', ''):
            with self.subTest(run_id=rid):
                with self.assertRaises(ValueError):
                    runner.validate(dict(self.VALID, run_id=rid))

    def test_channels_and_valid_mac_sanity(self):
        self.assertIn(6, runner.CHANNELS)
        self.assertIn(36, runner.CHANNELS)
        self.assertIn(165, runner.CHANNELS)
        self.assertNotIn(15, runner.CHANNELS)
        self.assertNotIn(90, runner.CHANNELS)
        self.assertTrue(runner.valid_mac(MAC))
        self.assertFalse(runner.valid_mac('ff:ff:ff:ff:ff:ff'))   # multicast bit
        self.assertFalse(runner.valid_mac('00:00:00:00:00:00'))   # null
        self.assertFalse(runner.valid_mac('58:d3:12:ad:4d:2'))
        self.assertFalse(runner.valid_mac(None))


class CheckEapUser(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, name, text, mode=0o600):
        p = self.dir / name
        p.write_text(text)
        p.chmod(mode)
        return str(p)

    def test_wildcard_quoted_bare_space_and_tab(self):
        for text in ('* "pass" [0]\n', '"*" "pass" [2]\n', '*\t"pass"\n',
                     't "pass" [2]\n', '"t-md5" "hash:00" [2]\n'):
            with self.subTest(text=text):
                self.assertEqual(len(runner.check_eap_user(self.write('u', text))), 1)

    def test_rejects_without_wildcard_or_phase2_entry(self):
        p = self.write('u', '"alice" "pass" [0]\n"bob" "pass" [0]\n')
        with self.assertRaises(ValueError):
            runner.check_eap_user(p)

    def test_rejects_loose_mode(self):
        p = self.write('u', '* "pass"\n', mode=0o644)
        with self.assertRaises(ValueError):
            runner.check_eap_user(p)

    def test_rejects_empty_and_comments_only(self):
        for text in ('', '\n\n', '# only a comment\n'):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    runner.check_eap_user(self.write('u', text))

    def test_rejects_symlink(self):
        target = self.write('target', '* "pass"\n')
        link = self.dir / 'link'
        link.symlink_to(target)
        with self.assertRaises(ValueError):
            runner.check_eap_user(str(link))


class RadiusConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_hex_ssid_modes_and_paths(self):
        c = {'iface': 'wlan9', 'ssid': 'Test-AP', 'channel': 6}
        text = runner.radius_config(c, '/usr/sbin/hostapd-wpe', self.dir, self.dir)
        self.assertIn('ssid2=' + 'Test-AP'.encode().hex(), text)
        self.assertIn('hw_mode=g', text)          # channel <= 14
        self.assertIn('channel=6', text)
        self.assertIn('eap_server=1', text)
        self.assertIn('ieee8021x=1', text)
        self.assertIn(f'eap_user_file={self.dir / "eap_user"}', text)
        self.assertIn(f'wpe_logfile={self.dir / "hostapd-wpe.log"}', text)
        self.assertIn('private_key_passwd=whatever', text)
        # 5 GHz channel switches hw_mode
        text5 = runner.radius_config(dict(c, channel=36), '/usr/sbin/hostapd-wpe', self.dir, self.dir)
        self.assertIn('hw_mode=a', text5)
        # hex form means an SSID cannot inject config lines
        evil = runner.radius_config(dict(c, ssid='x\ninterface=eth0'), '/usr/sbin/hostapd-wpe', self.dir, self.dir)
        self.assertNotIn('interface=eth0', evil)


if __name__ == '__main__':
    unittest.main()
