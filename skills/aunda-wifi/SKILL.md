---
name: aunda-wifi
description: "Hack / crack / audit a Wi-Fi network (authorized only). Triggers on 'hack wifi', 'crack wifi', 'pentest wifi', 'เจาะ wifi', 'แฮก wifi'. Scans the air itself, lets the operator pick an AP, THEN confirms authorization before touching it."
version: 1.0.0
author: aunda
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Pentest, Aunda, WiFi]
---

# Aunda Wi-Fi mission — scan, pick, then authorize (authorized only)

The operator says something like **"Hack Wifi ให้หน่อย"** and names no target. Do NOT ask them to
type an ESSID or BSSID, and do NOT ask about authorization yet. Discover what is on the air first,
let them pick, and only then confirm they are authorized to test the one they chose.

These tools run in the **Parallels Kali VM** over its passed-through USB Wi-Fi adapter. The VM must
be up (`aunda_vm_up`) with monitor mode available.

## Step 1 — scan and show the choices
Call `wifi_scan` right away (it is passive discovery — no target, no deauth, no approval). Take its
`options` (already strongest-signal first) and show them to the user as a pick list — nothing else,
just the question and the options:

```
Which one?
o Jpn_5.G      (58:d3:...:2b, ch36, WPA2, -52dBm)
o Jpn_2.4.G    (58:d3:...:2a, ch6,  WPA2, -40dBm)
o Japan        ...
```

- One line per AP: ESSID (or `(hidden)`), a short BSSID, channel, privacy, signal (dBm).
- A `(hidden)` network is still pickable — the user selects it and you use its BSSID.
- If the scan found nothing, say so and offer to scan again for longer (`duration`), or check the
  adapter/monitor mode. Never invent an AP that was not in the scan.

## Step 2 — the user picks
Wait for the user to choose one of the listed APs (by name or number). The BSSID comes from the
scan result for that row — never from anything the user typed.

## Step 3 — NOW confirm authorization (consent)
Only after they have picked, call `wifi_scope(action='add', target=<the chosen ESSID or BSSID>)`.
That pops the fresh approval prompt — this is the consent step, and it is where the operator
confirms they own or have written authorization to test that network. If they decline, stop: the
target is not added and nothing is captured. This is the single authorization gate — do not ask for
authorization before the user has picked, and do not re-ask it per later command.

## Step 4 — capture the handshake
`wifi_capture(bssid=<chosen>)`. It auto-detects the channel, captures for a bounded time, and tells
you whether a handshake/PMKID was caught and the VM-side file path. Leave `deauth` off first; only
turn it on if no handshake comes and the user agrees — deauth is disruptive and asks for its own
fresh approval the first time per target per session.

**Capture quality pitfalls**
- If `wifi_capture` returns `handshake_captured: true` but `hash22000_ready: false`, the `.cap` file
  may lack a proper radiotap header or have too many deauth frames. Run `hcxpcapngtool -o out.22000 file.cap`
  in the VM to verify; if it reports "no hashes written", "missing EAPOL M1", or "too many deauthentication frames",
  the capture is not crackable.
- Excessive deauth (thousands of frames) makes the AP reset its EAPOL timer — the handshake becomes invalid.
  Use `deauth=false` first and wait longer; only enable deauth if no client is present to reconnect naturally.
- Passive capture fails when zero clients are associated. If `wifi_capture` returns `handshake_captured: false`
  after the timeout, deauth is the only path — but confirm with the user first.
- For manual control, use `hcxdumptool -i wlan0 -c <channel>a -w file.pcapng --exitoneapol=3` (root required).
  The `--exitoneapol=3` flag exits on first valid EAPOL M1M2M3; `--exitoneapol=1` exits on PMKID.

## Step 5a — ask WHERE to crack: VM (CPU) or Mac (GPU)
Before cracking, ask the user which backend (do not assume — let them pick):
- **`vm`** — crack in the Kali VM on CPU. Slow, but self-contained.
- **`mac`** — copy the capture out to the Mac and crack on its GPU (`hashcat` via OpenCL on the Apple
  chip). Much faster; the capture still happened in the VM. This is usually the better choice.

The crack is offline, so the backend is purely a speed/where question — the USB Wi-Fi adapter is not
involved either way.

## Step 5b — ask WHICH method (show predicted times)
Call `wifi_crack(action='methods', backend=<their pick>, essid=<the picked name>)`. It benchmarks
that backend's real hashrate and returns each method with its predicted ETA (= keyspace ÷ hashrate).
Present them as a pick list, e.g.:

```
เลือกวิธี crack (backend: mac/GPU ~114k H/s):
o wordlist       rockyou · ~2 นาที
o wordlist+rules ทุกความยาว+การแปลง · ~2 ชม.
o essid_seed     คำจากชื่อเน็ต+rules · ~1 วินาที
o digits 8       เลข 8 หลัก · ~15 นาที
o phone_th       เบอร์มือถือไทย 10 หลัก · ~2.4 ชม.
o custom         ใส่ mask เอง
o Auto (แนะนำ)    ไล่ทุกวิธีตามลำดับให้อัตโนมัติ
```

The options come straight from the `methods` result — the user selects (no typing a method name).
Whether that selection renders as an arrow-key menu depends on the front-end; the tool only supplies
the choices.

## Step 5c — crack offline
Run the user's pick: `wifi_crack(action='start', backend=<their pick>, capture=<capture_22000 or
capture_cap>, essid=<the picked name>, attack=<their method, or 'auto'>)`. Pass the ESSID — it seeds
the `essid_seed` phase (keys are often the network name + a suffix, e.g. `Jpn2024`). `attack='auto'`
runs the staged plan (wordlist → rules → essid_seed → digits 8/9/10 → phone_th → vendor → lower/alnum
→ combinator), stopping at the first hit. It runs detached with no time cap by default; poll with
`wifi_crack(action='status', run_id=..., backend=...)` and stop anytime with `action='cancel'`.
Report the recovered ESSID/password, or that it was not cracked and which phases ran. For a known
shape pass a single `attack='mask'` with `mask`, or add the opt-in `mixed9` phase via `phase_order`.

**If `wifi_crack` says "No crackable hash"**: the `.cap` lacks a valid handshake/PMKID. Convert with
`hcxpcapngtool` to confirm, then re-capture (longer passive, or with deauth if authorized).

## Optional — where is it?
`wifi_locate(bssid=<chosen>)` geolocates the AP via WiGLE (needs a WiGLE key and the target already
in wifi-scope). Use it only if the user asks where the AP physically is.

## Rules
- Authorized networks only. The scan is passive; the authorization gate is Step 3, and it is the
  user's to approve — you cannot self-authorize a target.
- Pick from the live scan, never a hand-typed MAC (a typed `Name:MAC` is not proof of the BSSID).
- Everything is audited. Capture/deauth stay gated; cracking is offline and runs unprompted.
