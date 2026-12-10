#!/usr/bin/env python3
"""Unit tests for the aunda-parallels wifi tools: the model may not self-authorize a target,
and a capture verifies the BSSID is on air instead of trusting a user-typed 'Name:MAC'."""
import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock
import subprocess
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent / "plugins" / "aunda-parallels" / "__init__.py"
spec = importlib.util.spec_from_file_location("aunda_parallels", PLUGIN)
ap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ap)


class WifiScopeGate(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / "wifi-scope"
        self.orig_file, self.orig_ask = ap._wifi_scope_file, ap.ask_once
        ap._wifi_scope_file = lambda: self.tmp
        self.addCleanup(lambda: setattr(ap, "_wifi_scope_file", self.orig_file))
        self.addCleanup(lambda: setattr(ap, "ask_once", self.orig_ask))

    def _add(self, approved):
        ap.ask_once = lambda *a, **k: approved
        return json.loads(ap.wifi_scope(ctx=None, args={"action": "add", "target": "Jpn"}))

    def test_add_denied_without_human_approval(self):
        res = self._add(False)
        self.assertTrue(res.get("denied"))
        self.assertFalse(self.tmp.exists())  # nothing written

    def test_add_allowed_with_human_approval(self):
        res = self._add(True)
        self.assertIn("Jpn", res.get("wifi_scope", []))

    def test_remove_needs_no_gate(self):
        self.tmp.write_text("Jpn\n")
        ap.ask_once = lambda *a, **k: (_ for _ in ()).throw(AssertionError("remove must not prompt"))
        res = json.loads(ap.wifi_scope(ctx=None, args={"action": "remove", "target": "Jpn"}))
        self.assertEqual(res.get("wifi_scope"), [])


class CaptureVerifiesBssid(unittest.TestCase):
    def test_script_always_probes_and_reports_essid(self):
        script = ap._capture_script("wlan0", "AC:07:75:16:DB:FA", None, "/tmp/x", 90, False, "")
        self.assertIn("SEEN=yes", script)
        self.assertIn("SEEN=no", script)
        self.assertIn("OBSERVED_ESSID=", script)

    def test_script_disables_power_save(self):
        script = ap._capture_script("wlan0", "AC:07:75:16:DB:FA", None, "/tmp/x", 90, False, "")
        self.assertIn("set power_save off", script)
        self.assertIn("POWERSAVE=", script)

    def test_pmkid_script_is_clientless_scoped_and_banded(self):
        s24 = ap._pmkid_script("wlan0", "58:D3:12:AD:4D:2A", 6, "/tmp/x", 90)
        self.assertIn("hcxdumptool", s24)
        self.assertIn('--bpfc="wlan addr3 $MAC"', s24)   # restrict to the one BSSID (scope guard)
        self.assertIn("-c 6a", s24)                       # 2.4 GHz band suffix
        self.assertNotIn("aireplay-ng --deauth", s24)     # clientless: no deauth
        self.assertIn("hcxpcapngtool -o", s24)            # converts to .22000
        self.assertIn("-c 36b", ap._pmkid_script("wlan0", "x", 36, "/tmp/x", 90))   # 5 GHz band
        self.assertIn("-F", ap._pmkid_script("wlan0", "x", None, "/tmp/x", 90))     # unknown -> all freqs

    def test_deauth_runs_injection_self_test(self):
        on = ap._capture_script("wlan0", "AC:07:75:16:DB:FA", 6, "/tmp/x", 90, True, "")
        self.assertIn("aireplay-ng --test", on)          # injection self-test present
        self.assertIn("INJECTION=ok", on)
        self.assertIn("INJECTION=fail", on)
        self.assertIn('[ "$DEAUTH" = "1" ]', on)         # gated: only runs when deauth is on
        off = ap._capture_script("wlan0", "AC:07:75:16:DB:FA", 6, "/tmp/x", 90, False, "")
        self.assertIn("DEAUTH=0", off)                   # deauth off -> the gated block stays inert

    def test_is_bssid(self):
        self.assertTrue(ap._is_bssid("ac:07:75:16:db:fa"))
        self.assertFalse(ap._is_bssid("Jpn"))
        self.assertFalse(ap._is_bssid("Jpn:ac:07:75:16:db:fa"))

    def test_scan_script_is_generic(self):
        s = ap._scan_script("wlan0", "/tmp/scan", 20)
        self.assertIn("airodump-ng --output-format csv", s)
        self.assertNotIn("--bssid", s)          # a discovery scan names no target
        for hard in ("58:d3", "ac:07", "Jpn", "Japan"):
            self.assertNotIn(hard, s)           # nothing hard-coded


class ResolveEssidToBssid(unittest.TestCase):
    # a real airodump-ng CSV: header row, two APs (same name on 2.4 + 5 GHz), then the client section
    CSV = (
        "\r\n"
        "BSSID, First time seen, Last time seen, channel, Speed, Privacy, Cipher, Authentication, "
        "Power, # beacons, # IV, LAN IP, ID-length, ESSID, Key\r\n"
        "58:D3:12:AD:4D:2A, t, t,  6, 130, WPA2, CCMP, PSK, -40, 10, 0, 0.0.0.0,  5, Jpn_2.4.G, \r\n"
        "58:D3:12:AD:4D:2B, t, t, 36, 780, WPA2, CCMP, PSK, -52, 10, 0, 0.0.0.0,  6, Jpn_5.G, \r\n"
        "AA:BB:CC:DD:EE:FF, t, t, 11, 130, WPA2, CCMP, PSK, -70, 10, 0, 0.0.0.0,  8, Neighbour, \r\n"
        "\r\n"
        "Station MAC, First time seen, Last time seen, Power, # packets, BSSID, Probed ESSIDs\r\n"
        "11:22:33:44:55:66, t, t, -48, 5, 58:D3:12:AD:4D:2B,\r\n"
    )

    def test_parses_by_header_not_offset(self):
        aps = ap._parse_ap_csv(self.CSV)
        self.assertEqual(len(aps), 3)  # client section excluded
        jpn5 = [a for a in aps if a["essid"] == "Jpn_5.G"][0]
        self.assertEqual(jpn5["bssid"], "58:d3:12:ad:4d:2b")
        self.assertEqual(jpn5["channel"], "36")
        self.assertEqual(jpn5["power"], "-52")      # signal is parsed for ranking
        self.assertEqual(jpn5["privacy"], "WPA2")

    def test_power_sort_puts_strongest_first(self):
        aps = ap._parse_ap_csv(self.CSV)
        ordered = sorted(aps, key=ap._power_val, reverse=True)
        self.assertEqual(ordered[0]["essid"], "Jpn_2.4.G")   # -40 is nearer 0 than -52 / -70
        self.assertEqual(ordered[-1]["essid"], "Neighbour")  # -70 weakest

    def test_match_is_exact_and_case_insensitive(self):
        aps = ap._parse_ap_csv(self.CSV)
        hit = [a for a in aps if a["essid"].lower() == "jpn_5.g"]
        self.assertEqual([a["bssid"] for a in hit], ["58:d3:12:ad:4d:2b"])
        self.assertEqual([a for a in aps if a["essid"].lower() == "jpn"], [])  # not a prefix match


class BssidFromWifiAddr(unittest.TestCase):
    APS = [{"bssid": "58:d3:12:ad:4d:2a", "channel": "6", "essid": "Jpn_2.4.G"},
           {"bssid": "58:d3:12:ad:4d:2b", "channel": "36", "essid": "Jpn_5.G"},
           {"bssid": "aa:bb:cc:dd:ee:ff", "channel": "11", "essid": "Neighbour"}]

    def test_router_prefix_is_first_five_octets(self):
        self.assertEqual(ap._router_prefix("58:D3:12:AD:4D:2B"), "58:d3:12:ad:4d")

    def test_finds_real_bssid_from_an_adjacent_or_label_addr(self):
        # the user typed ...4d:28 (a base/label MAC never on air); the router's live radios resolve
        found = ap._same_router_aps(self.APS, "58:d3:12:ad:4d:28")
        self.assertEqual(sorted(a["bssid"] for a in found),
                         ["58:d3:12:ad:4d:2a", "58:d3:12:ad:4d:2b"])

    def test_does_not_pull_in_a_different_router(self):
        found = ap._same_router_aps(self.APS, "58:d3:12:ad:4d:2b")
        self.assertNotIn("aa:bb:cc:dd:ee:ff", [a["bssid"] for a in found])

    def test_empty_scan_is_safe(self):
        self.assertEqual(ap._same_router_aps(None, "58:d3:12:ad:4d:2b"), [])


class CrackPlan(unittest.TestCase):
    # _crack_plan(attack, wordlist, rule, mask, digit_lengths, phase_order, essid="")
    def test_auto_order_is_cracks_per_second_not_keyspace(self):
        plan = [n for n, _ in ap._crack_plan("auto", "~/wl", "r", "", None, None, "Jpn")]
        # dictionary/rules/essid_seed come before any brute mask; exhaustive a-z/alnum are last
        self.assertLess(plan.index("wordlist"), plan.index("digits8"))
        self.assertLess(plan.index("rules"), plan.index("lower8"))
        self.assertLess(plan.index("essid_seed"), plan.index("digits8"))
        self.assertLess(plan.index("digits8"), plan.index("lower8"))
        self.assertIn("combinator", plan)

    def test_auto_tries_digit_lengths_8_9_10_and_phone(self):
        plan = [n for n, _ in ap._crack_plan("auto", "~/wl", "r", "", None, None, "Jpn")]
        self.assertEqual([n for n in plan if n.startswith("digits")], ["digits8", "digits9", "digits10"])
        self.assertIn("phone_th", plan)  # 10-digit TH mobile

    def test_explicit_digit_len_overrides_the_range(self):
        plan = [n for n, _ in ap._crack_plan("auto", "~/wl", "r", "", [10], ["digits"], "")]
        self.assertEqual(plan, ["digits10"])

    def test_digit_mask_floored_at_wpa2_minimum(self):
        # a 4-digit secret can never match a WPA2 handshake (min 8) -> floored, not run as ?d*4
        self.assertEqual([n for n, _ in ap._crack_plan("auto", "~/wl", "r", "", [4], ["digits"], "")], ["digits8"])

    def test_essid_seed_skipped_without_essid_but_present_with_one(self):
        self.assertEqual(ap._crack_plan("auto", "~/wl", "r", "", None, ["essid_seed"], ""), [])
        self.assertEqual([n for n, _ in ap._crack_plan("auto", "~/wl", "r", "", None, ["essid_seed"], "Jpn")],
                         ["essid_seed"])

    def test_essid_seed_words_from_network_name(self):
        words = ap._essid_seed_words("Jpn_5.G")
        self.assertIn("Jpn", words)       # split on separators
        self.assertIn("jpn", words)       # lowercased variant (rules capitalize / append later)
        self.assertEqual(ap._essid_seed_words(""), [])

    def test_mixed9_is_opt_in_not_default(self):
        self.assertNotIn("mixed9", [n for n, _ in ap._crack_plan("auto", "~/wl", "r", "", None, None, "x")])
        plan = ap._crack_plan("auto", "~/wl", "r", "", None, ["mixed9"], "")
        self.assertEqual([n for n, _ in plan], ["mixed9"])
        self.assertIn("?u?l?l?l?l?l?l?d?d", plan[0][1])  # upper + 6 lower + 2 digits

    def test_single_mode_is_one_phase(self):
        self.assertEqual([n for n, _ in ap._crack_plan("mask", "~/wl", "r", "?d?d?d?d?d?d?d?d", None, None)], ["mask"])
        self.assertEqual(ap._crack_plan("mask", "~/wl", "r", "", None, None), [])  # mask mode needs a mask

    def test_driver_is_detached_bounded_and_stops_on_crack(self):
        plan = ap._crack_plan("auto", "~/wordlists/rockyou.txt", "/usr/share/hashcat/rules/best64.rule",
                              "", None, None, "Jpn")
        seed = ap._essid_seed_words("Jpn")
        s = ap._crack_launch_script("/tmp/aunda_wifi/crack-deadbeef12", "/tmp/x-01.cap", 0, 3600, plan, seed)
        self.assertIn("setsid nohup bash", s)                 # survives the SSH call
        self.assertIn("--runtime $RT", s)                     # honours the (optional) budget
        self.assertIn('echo cracked > "$JOB/state"', s)       # first hit stops the plan
        self.assertIn('> "$SEED"', s)                         # essid_seed wordlist is written
        self.assertIn("MODE=22000", s)                        # hash family is a driver variable ...
        self.assertIn('"$HC" -m "$MODE"', s)                  # ... so -m 5500 reuses the same driver

    def test_wordlist_tilde_expands_in_vm(self):
        # a leading ~/ must become $HOME/ in-VM, not a frozen literal, yet still be injection-safe
        _, spec = ap._crack_plan("wordlist", "~/wordlists/rockyou.txt", "r", "", None, None)[0]
        self.assertIn('"$HOME"/', spec)
        self.assertNotIn("'~/wordlists", spec)

    def test_jobdir_rejects_path_injection(self):
        self.assertIsNone(ap._crack_jobdir("../../etc/passwd"))
        self.assertIsNone(ap._crack_jobdir(""))
        self.assertEqual(ap._crack_jobdir("deadbeef12ab"), "/tmp/aunda_wifi/crack-deadbeef12ab")


class CrackBackend(unittest.TestCase):
    def test_backend_defaults_to_mac_and_validates(self):
        self.assertEqual(ap._crack_backend({}), "mac")
        self.assertEqual(ap._crack_backend({"backend": "mac"}), "mac")
        with self.assertRaises(ValueError):
            ap._crack_backend({"backend": "bogus"})

    def test_jobdir_is_per_backend(self):
        self.assertTrue(ap._crack_jobdir("deadbeef", "mac").endswith("/.aunda/crack/crack-deadbeef"))
        self.assertEqual(ap._crack_jobdir("deadbeef", "vm"), "/tmp/aunda_wifi/crack-deadbeef")

    def test_backend_setup_picks_right_paths_and_binary(self):
        hc, opts, wl, rule = ap._crack_backend_setup(None, "vm", {})
        self.assertEqual(hc, "hashcat")
        self.assertIn("rockyou", wl)
        self.assertIn("/usr/share/hashcat", rule)
        hc, opts, wl, rule = ap._crack_backend_setup(None, "mac", {})
        self.assertEqual(opts, "--backend-ignore-metal")   # OpenCL path (brew Metal kernel is broken)
        self.assertIn("/opt/homebrew", rule)

    def test_launch_script_parametrizes_hashcat_and_is_cross_platform(self):
        plan = ap._crack_plan("wordlist", "~/wl", "r", "", [8], None)
        s = ap._crack_launch_script("/tmp/aunda_wifi/crack-deadbeef12", "/tmp/x.22000", 0, 0, plan,
                                    None, "/opt/homebrew/bin/hashcat", "--backend-ignore-metal")
        self.assertIn('HC=/opt/homebrew/bin/hashcat', s)
        self.assertIn('--backend-ignore-metal', s)
        self.assertIn('"$HC" -m "$MODE"', s)
        self.assertIn('MODE=22000', s)
        self.assertIn("command -v setsid", s)              # macOS has no setsid -> fallback branch

    def test_hashrate_parser_sums_units(self):
        txt = "Speed.#1.: 100.0 H/s\nSpeed.#2.: 1.5 kH/s\nSpeed.#3.: 2.0 MH/s"
        self.assertEqual(ap._parse_hashrate(txt), 100 + 1500 + 2_000_000)
        self.assertIsNone(ap._parse_hashrate("no speed here"))

    def test_eta_formatting(self):
        self.assertEqual(ap._human_eta(5e8 / 1), "infeasible (>10y)")
        self.assertTrue(ap._human_eta(90).endswith("m") or ap._human_eta(90).endswith("s"))
        self.assertIsNone(None if ap._human_eta(None) == "unknown" else 1)

    def test_phase_keyspace_math(self):
        self.assertEqual(ap._phase_keyspace("digits8", 0, 0, 0), 10 ** 8)
        self.assertEqual(ap._phase_keyspace("phone_th", 0, 0, 0), 10 ** 9)
        self.assertEqual(ap._phase_keyspace("rules", 1000, 50, 0), 50000)
        self.assertEqual(ap._phase_keyspace("lower8", 0, 0, 0), 26 ** 8)

    def test_parse_show_reads_password_and_decodes_essid(self):
        # hashcat -m 22000 --show: '<hash>:<password>'; hash has no ':', essid is hex field #4
        line = "WPA*01*4d4fe7aac3a2cecab195321ceb99a7d0*fc690c158264*f4747f87f9f4*686173686361742d6573736964***:hashcat!"
        keys = ap._parse_show([line])
        self.assertEqual(keys, [{"essid": "hashcat-essid", "password": "hashcat!"}])

    def test_methods_predicts_eta_from_benchmark_over_keyspace(self):
        # stub the backend exec: report 1 MH/s + a 1000-line wordlist + 10 rules
        orig = ap._crack_exec
        canned = ("BENCH:\nSpeed.#1.: 1.0 MH/s\nENDBENCH\nWLN=1000\nRULEN=10\n")
        fixture_home = tempfile.TemporaryDirectory(prefix='wifi-methods-')
        self.addCleanup(fixture_home.cleanup)
        environment = mock.patch.dict(os.environ, {'HOME': fixture_home.name})
        environment.start()
        self.addCleanup(environment.stop)
        def transport(ctx, backend, script, timeout):
            output = ('WIFI_BENCH_ID\n/fixture/hashcat\nvTEST\nDEVICES\nDevice: synthetic GPU\n'
                      if 'WIFI_BENCH_ID' in script else canned)
            return subprocess.CompletedProcess([], 0, output, '')
        ap._crack_exec = transport
        self.addCleanup(lambda: setattr(ap, "_crack_exec", orig))
        res = ap._crack_methods(None, "mac", "hashcat", "--backend-ignore-metal",
                                "~/wl", "r", "Jpn", [8], ["wordlist", "digits"])
        self.assertEqual(res["hashrate_hs"], 1_000_000)
        self.assertEqual(res["wordlist_lines"], 1000)
        wl = [m for m in res["methods"] if m["method"] == "wordlist"][0]
        d8 = [m for m in res["methods"] if m["method"] == "digits8"][0]
        self.assertEqual(wl["eta_seconds"], 0)             # 1000 / 1e6 < 1s -> int 0
        self.assertEqual(d8["eta_seconds"], 100)           # 1e8 / 1e6 = 100s


class AdviseHints(unittest.TestCase):
    def test_bounded_shape_builds_mask_and_keyspace(self):
        r = ap._advise_from_hints({"length": 8, "charset": ["lower", "digit"], "prefix": "Jpn", "suffix": "19"})
        self.assertEqual(r["attack"], "mask")
        self.assertEqual(r["mask"], "Jpn?1?1?119")
        self.assertEqual(r["mask_charset"], "?l?d")
        self.assertEqual(r["keyspace"], 36 ** 3)   # 3 middle positions over 36-char set

    def test_single_charset_uses_builtin_token(self):
        r = ap._advise_from_hints({"length": 10, "charset": ["digit"]})
        self.assertEqual(r["mask"], "?d" * 10)
        self.assertNotIn("mask_charset", r)
        self.assertEqual(r["keyspace"], 10 ** 10)

    def test_phone_and_brand_and_words_and_empty(self):
        self.assertEqual(ap._advise_from_hints({"is_phone_th": True})["mask"], "0" + "?d" * 9)
        self.assertNotIn("vendor", ap._advise_from_hints({"brand": "TP-Link"})["phase_order"])
        w = ap._advise_from_hints({"words": ["Somchai", "ACME"]})
        self.assertEqual(w["attack"], "auto")
        self.assertIn("somchai", w["words"])            # lowercased variant added
        self.assertEqual(ap._advise_from_hints({})["attack"], "auto")

    def test_invalid_length_is_rejected_instead_of_changed(self):
        with self.assertRaises(ValueError):
            ap._advise_from_hints({"length": 4, "charset": ["digit"]})

    def test_mask_charset_threads_into_spec(self):
        plan = ap._crack_plan("mask", "~/wl", "r", "Jpn?1?1?1", [8], None, "", None, "?l?d")
        self.assertIn("-1 '?l?d'", plan[0][1])

    def test_extra_words_enable_essid_seed_without_essid(self):
        plan = ap._crack_plan("auto", "~/wl", "r", "", [8], ["essid_seed"], "", ["acme"], "")
        self.assertEqual([n for n, _ in plan], ["essid_seed"])
        self.assertEqual(ap._crack_plan("auto", "~/wl", "r", "", [8], ["essid_seed"], "", None, ""), [])


class WifiScanPicker(unittest.TestCase):
    CSV = ResolveEssidToBssid.CSV

    def setUp(self):
        from unittest import mock
        self.stack = __import__('contextlib').ExitStack()
        self.addCleanup(self.stack.close)
        fixture_home = self.stack.enter_context(tempfile.TemporaryDirectory(prefix='wifi-picker-'))
        self.stack.enter_context(mock.patch.dict(os.environ, {'HOME': fixture_home}))
        self.stack.enter_context(mock.patch.object(ap, '_wifi_scope', return_value=set()))
        self.stack.enter_context(mock.patch.object(ap, '_audit'))
        import subprocess
        output = 'MODE=monitor\nCSV_BEGIN\n' + self.CSV + '\nCSV_END\nSCAN_DONE=yes\nCLEANUP=ok\n'
        self.stack.enter_context(mock.patch.object(ap, '_ssh_exec', return_value=subprocess.CompletedProcess([], 0, output, '')))

    def _scan(self):
        class C:
            def get_config(self, k, default=None): return default
        token = ap._scan.grant('picker', 'vm', 'fixture-call')
        return json.loads(ap.wifi_scan(ctx=C(), args={'device': 'vm', '_scan_ticket': token}, session_id='picker', tool_call_id='fixture-call'))

    def test_returns_pickable_options_strongest_first(self):
        res = self._scan()
        self.assertEqual(res["count"], 3)
        self.assertEqual(res["options"][0]["essid"], "Jpn_2.4.G")  # -40 strongest -> first
        self.assertEqual(res["options"][0]["index"], 1)
        self.assertIn("bssid", res["options"][0])

    def test_marks_in_scope_targets(self):
        ap._wifi_scope.return_value = {'jpn_5.g'}
        res = self._scan()
        jpn5 = [o for o in res["options"] if o["essid"] == "Jpn_5.G"][0]
        self.assertTrue(jpn5["in_scope"])
        self.assertFalse([o for o in res["options"] if o["essid"] == "Neighbour"][0]["in_scope"])


class WifiLocateGate(unittest.TestCase):
    def setUp(self):
        self.orig = ap._wifi_scope
        self.addCleanup(lambda: setattr(ap, "_wifi_scope", self.orig))

    def test_refuses_bssid_not_in_scope(self):
        ap._wifi_scope = lambda: set()  # empty scope authorizes nothing
        res = json.loads(ap.wifi_locate(ctx=None, args={"bssid": "AC:07:75:16:DB:FA"}))
        self.assertIn("wifi-scope", res.get("error", ""))

    def test_refuses_offline_mode(self):
        ap._wifi_scope = lambda: {"ac:07:75:16:db:fa"}
        orig_mode = ap._external_mode
        ap._external_mode = lambda ctx: "off"
        self.addCleanup(lambda: setattr(ap, "_external_mode", orig_mode))
        res = json.loads(ap.wifi_locate(ctx=None, args={"bssid": "AC:07:75:16:DB:FA"}))
        self.assertIn("off", res.get("error", "").lower())

    def test_rejects_non_bssid(self):
        res = json.loads(ap.wifi_locate(ctx=None, args={"bssid": "Jpn"}))
        self.assertIn("BSSID", res.get("error", ""))


class CaptureDetached(unittest.TestCase):
    def test_launch_script_is_detached_with_marker(self):
        s = ap._cap_launch_script("/tmp/aunda_wifi/abc123", "echo MON=wlan0mon")
        self.assertIn("setsid nohup bash", s)
        self.assertIn("/tmp/aunda_wifi/abc123.stdout", s)
        self.assertIn("__CAP_DONE__", s)
        self.assertIn("STARTED", s)

    def test_meta_roundtrip_and_path_guard(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, HOME=tmp):
            rid = 'deadbeef1234'
            ap._cap_meta_save(rid, {'bssid': 'aa:bb', 'method': 'pmkid'})
            self.assertEqual((ap._cap_meta_load(rid) or {}).get('method'), 'pmkid')
            self.assertIsNone(ap._cap_meta_path('../etc/passwd'))

    def _patch(self):
        o = (ap._save_artifact, ap._audit, ap._vm_name)
        ap._save_artifact = lambda *a, **k: None
        ap._audit = lambda *a, **k: None
        ap._vm_name = lambda ctx: "Kali"
        self.addCleanup(lambda: (setattr(ap, "_save_artifact", o[0]),
                                 setattr(ap, "_audit", o[1]), setattr(ap, "_vm_name", o[2])))

    def test_finish_builds_handshake_record(self):
        self._patch()
        class C:
            def get_config(self, k, default=None): return "Kali" if k == "vm" else default
        sout = "MON=wlan0mon\nSEEN=yes\nHANDSHAKE=yes\nHASH22000=yes\nPOWERSAVE=off\n__CAP_DONE__"
        r = json.loads(ap._capture_finish(C(), "abc123", "s", "/tmp/aunda_wifi/abc123", sout,
                       {"bssid": "58:d3:12:ad:4d:2a", "essid": "Jpn", "deauth": False,
                        "method": "handshake", "chan": 6, "iface": "wlan0", "mode": "auto"}))
        self.assertTrue(r["handshake_captured"])
        self.assertTrue(r["hash22000_ready"])
        self.assertIn("VM", r["runs_on"])
        self.assertEqual(r["capture_22000"], "/tmp/aunda_wifi/abc123.22000")

    def test_finish_builds_pmkid_record(self):
        self._patch()
        class C:
            def get_config(self, k, default=None): return default
        sout = "RC=0\nHASH22000=yes\nPMKID=yes\n__CAP_DONE__"
        r = json.loads(ap._capture_finish(C(), "abc123", "s", "/tmp/aunda_wifi/abc123", sout,
                       {"method": "pmkid", "bssid": "x", "essid": "", "chan": 6}))
        self.assertTrue(r["pmkid_captured"])
        self.assertEqual(r["method"], "pmkid")

    def test_failed_capture_cannot_advertise_usable_hash(self):
        from unittest.mock import patch
        class C:
            def get_config(self, key, default=None): return default
        for diagnostics in ('RC=134\n', 'Aborted\n', 'ERROR=capture_backend_failed\n'):
            with patch.object(ap, '_save_artifact') as save, patch.object(ap, '_audit'):
                result = json.loads(ap._capture_finish(C(), 'abc123', 's', '/tmp/test',
                    'SEEN=yes\nHASH22000=yes\n' + diagnostics + '__CAP_DONE__', {}))
                self.assertEqual(result['state'], 'failed')
                self.assertFalse(result['hash22000_ready'])
                self.assertIsNone(result['capture_22000'])
                self.assertEqual(save.call_args.args[2], result)


class RunsOnBadge(unittest.TestCase):
    def test_badge_distinguishes_vm_and_mac(self):
        self.assertIn("Mac", ap._runs_on(None, "mac"))
        vm = ap._runs_on(None, "vm")
        self.assertIn("VM", vm)
        self.assertIn("Kali", vm)


class VmIpDiscovery(unittest.TestCase):
    """The VM IP is DHCP — it must be auto-discovered from Parallels, never hardcoded."""
    class Ctx:
        def get_config(self, k, default=None):
            return "Kali Linux 2026.2 ARM64" if k == "vm" else default

    def setUp(self):
        self.o_prlctl, self.o_vmip, self.o_cache = ap._prlctl_run, ap._vm_ip, ap._cached_vm_ip
        self.o_env = os.environ.get("AUNDA_PARALLELS_SSH")
        os.environ.pop("AUNDA_PARALLELS_SSH", None)
        ap._VM_IP_CACHE.update(ip=None, ts=0.0)
        self.addCleanup(self._restore)

    def _restore(self):
        ap._prlctl_run, ap._vm_ip, ap._cached_vm_ip = self.o_prlctl, self.o_vmip, self.o_cache
        ap._VM_IP_CACHE.update(ip=None, ts=0.0)
        if self.o_env is None:
            os.environ.pop("AUNDA_PARALLELS_SSH", None)
        else:
            os.environ["AUNDA_PARALLELS_SSH"] = self.o_env

    def test_discover_parses_prlctl_f_and_skips_loopback(self):
        out = ("UUID  STATUS  IP_ADDR  NAME\n"
               "{y}  running  169.254.1.1  Other VM\n"
               "{x}  running  192.168.1.189  Kali Linux 2026.2 ARM64\n")
        ap._prlctl_run = lambda a, timeout=30: type("P", (), {"stdout": out, "stderr": ""})()
        self.assertEqual(ap._discover_vm_ip(self.Ctx()), "192.168.1.189")

    def test_ssh_target_uses_discovery_not_a_hardcoded_ip(self):
        ap._vm_ip = lambda ctx: "192.168.1.189"
        self.assertEqual(ap._ssh_target(self.Ctx()), "parallels@192.168.1.189")

    def test_env_pin_overrides_discovery(self):
        os.environ["AUNDA_PARALLELS_SSH"] = "kali@10.0.0.9"
        ap._vm_ip = lambda ctx: "192.168.1.189"
        self.assertEqual(ap._ssh_target(self.Ctx()), "kali@10.0.0.9")

    def test_no_ip_anywhere_returns_empty_never_a_guess(self):
        ap._vm_ip = lambda ctx: None
        ap._cached_vm_ip = lambda: None
        self.assertEqual(ap._ssh_target(self.Ctx()), "")  # -> _vm_reachable gives a clear hint

    def test_no_hardcoded_vm_ip_default(self):
        src = PLUGIN.read_text()
        self.assertNotIn("192.168.", src)      # no stale LAN IP baked in
        self.assertNotIn("10.211.55.", src)    # nor the old Parallels-shared default


if __name__ == "__main__":
    unittest.main()
