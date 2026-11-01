#!/usr/bin/env python3
"""The aunda-workflow CVE gate must not loop on read-only / help / searchsploit commands,
while still gating real scan/attack commands until a CVE lookup happens."""
import importlib.util
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent / "plugins" / "aunda-workflow" / "__init__.py"
spec = importlib.util.spec_from_file_location("aunda_workflow", PLUGIN)
wf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wf)

SID = "s1"


class WorkflowGate(unittest.TestCase):
    def setUp(self):
        wf._pending.clear()

    def arm(self, command, returncode=0):
        """Simulate an aunda_vm_run result for `command`, then whether the next one is gated."""
        import json
        result = json.dumps({"command": command, "returncode": returncode, "stdout": "banner v1.2.3"})
        wf._on_transform_tool_result(tool_name="aunda_vm_run", args={"command": command},
                                     result=result, session_id=SID)

    def blocked(self, command):
        return wf._on_pre_tool_call(tool_name="aunda_vm_run", args={"command": command}, session_id=SID)

    def test_scan_arms_then_next_scan_is_gated(self):
        self.arm("nmap -sV 10.0.0.5")
        self.assertIn(SID, wf._pending)
        self.assertEqual(self.blocked("nikto -h 10.0.0.5"), {"action": "block", "message": wf.GATE_MSG})

    def test_informational_does_not_arm(self):
        for cmd in ("cat /tmp/x-01.csv", "ls -la /tmp", "hcxdumptool -h", "searchsploit pmkid",
                    "sudo timeout 30 ip link show", "grep -i handshake out.txt"):
            wf._pending.clear()
            self.arm(cmd)
            self.assertNotIn(SID, wf._pending, cmd)

    def test_informational_never_blocked_even_when_pending(self):
        self.arm("nmap -sV 10.0.0.5")          # gate is armed
        self.assertIsNone(self.blocked("cat /tmp/scan-01.csv"))
        self.assertIsNone(self.blocked("searchsploit vsftpd"))
        self.assertIsNone(self.blocked("hcxdumptool --help"))

    def test_web_lookup_clears_the_gate(self):
        self.arm("nmap -sV 10.0.0.5")
        wf._on_pre_tool_call(tool_name="web_search", args={}, session_id=SID)
        self.assertNotIn(SID, wf._pending)
        self.assertIsNone(self.blocked("sqlmap -u http://t/"))

    def test_failed_command_does_not_arm(self):
        # a root-less / errored scan revealed nothing — it must not gate the corrected retry
        self.arm("airodump-ng wlan0", returncode=1)
        self.assertNotIn(SID, wf._pending)
        self.assertIsNone(self.blocked("sudo airodump-ng wlan0"))

    def test_wifi_commands_never_arm_or_get_gated(self):
        # WiFi capture/crack reveals no product+version for a CVE lookup -> must not trip the gate
        self.arm("nmap -sV 10.0.0.5")                       # arm the gate first
        for cmd in ("airodump-ng --bssid AA:BB:CC:DD:EE:FF -c 6 wlan0",
                    "sudo timeout 60 hcxdumptool -i wlan0 -c 4 -w x.pcapng",
                    "aireplay-ng --deauth 4 -a AA:BB:CC:DD:EE:FF wlan0",
                    "aircrack-ng x-01.cap", "hcxpcapngtool -o x.22000 x.cap"):
            self.assertIsNone(self.blocked(cmd), cmd)       # not blocked by the pending gate
            wf._pending.clear()
            self.arm(cmd)
            self.assertNotIn(SID, wf._pending, cmd)         # and does not arm it either

    def test_gate_message_does_not_advertise_a_bypass(self):
        self.assertNotIn("AUNDA_WORKFLOW_SOFT", wf.GATE_MSG)
        self.assertIn("Do NOT", wf.GATE_MSG)

    def test_soft_flag_warns_only(self, ):
        self.arm("nmap -sV 10.0.0.5")
        import os
        os.environ["AUNDA_WORKFLOW_SOFT"] = "1"
        self.addCleanup(os.environ.pop, "AUNDA_WORKFLOW_SOFT", None)
        self.assertIsNone(self.blocked("nikto 10.0.0.5"))


if __name__ == "__main__":
    unittest.main()
