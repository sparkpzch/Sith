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

**Known environment (current setup):**
- VM SSH is DHCP; the configured target is in `config/aunda.env` (currently `parallels@192.168.1.177`).
  If the VM is unreachable, the IP likely changed — ask the operator, don't guess.
- USB adapter = RTL8821CU running the `rtl8821cu` driver (injection works). Capture auto-disables
  power-save and, for `deauth`, self-tests injection.
- **Cracking must run on the Mac GPU** (`wifi_crack(backend='mac')`): the Kali ARM64 VM has no
  OpenCL device, so hashcat cannot run inside it. Never hand-run hashcat in the VM.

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

**Scope matching is case-insensitive**: the scan may return `Jpn_5.G` but the scope file stores
`jpn_5.g` — both work. Use the exact ESSID or BSSID from the scan `options` for `wifi_capture`;
the scope check normalizes both sides.

**The approval popup may not appear** (e.g. `aunda_autoapprove` is off but the mechanism is
silent). After `wifi_scope(action='add')`, verify with `wifi_scope(action='status')` that the
BSSID/ESSID is in the file (`~/.aunda/wifi-scope`). If it is listed, proceed to capture — the
scope gate is satisfied even without a visible popup.

## Step 3.5 — check for associated clients BEFORE capture
Before attempting capture, verify the target AP has at least one client (station) associated.
Use `wifi_capture` output (`observed_essid` present, or check `wifi_scan` for client data) or run
`airodump-ng --bssid <BSSID> -c <CH> wlan0 --output-format csv -w /tmp/check` for 10–15 s and read
the CSV `Station MAC` section. If **zero clients**, a handshake is impossible (nothing to deauth) —
go straight to the clientless **PMKID** method in the next step instead of waiting.

## Step 3.7 — ask WHICH capture method (handshake vs PMKID)
Ask the user (offer as a choice, don't assume):
- **handshake** — records the 4-way handshake. Needs a **client connected** to the AP; use `deauth`
  to force it to reconnect. Use when a device is associated (seen in Step 3.5).
- **PMKID (clientless)** — the adapter asks the AP itself and grabs the PMKID; **no client needed,
  no deauth**. Use when no client is connected. Works only if the AP exposes a PMKID (most WPA2 home
  routers do; WPA3 / PMF / PMKID-disabled do not → fall back to handshake).

Rule of thumb: **client present → handshake; no client → PMKID**. If PMKID returns nothing, tell the
user the AP likely doesn't expose one and offer handshake (needs a client).

## Step 4 — capture
Handshake: `wifi_capture(bssid=<chosen>, method='handshake')` — leave `deauth` off first; turn it on
only if no handshake comes and the user agrees (disruptive; fresh approval the first time per target
per session). Clientless: `wifi_capture(bssid=<chosen>, method='pmkid')` — no client/deauth needed;
it targets only the scoped BSSID. Either way it auto-detects the channel, is bounded/self-terminating,
and reports whether a handshake/PMKID was caught plus the VM-side `capture_22000` path for wifi_crack.

**Capture quality pitfalls**
- If `wifi_capture` returns `handshake_captured: true` but `hash22000_ready: false`, the `.cap` file
  may lack a proper radiotap header or have too many deauth frames. Run `hcxpcapngtool -o out.22000 file.cap`
  in the VM to verify; if it reports "no hashes written", "missing EAPOL M1", or "too many deauthentication frames",
  the capture is not crackable.
- Excessive deauth (thousands of frames) makes the AP reset its EAPOL timer — the handshake becomes invalid.
  Use `deauth=false` first and wait longer; only enable deauth if no client is present to reconnect naturally.
- **Passive capture fails when zero clients are associated.** If `wifi_capture` returns `handshake_captured: false`
  after the timeout, deauth is the only path — but confirm with the user first.
- **Driver/VM limitations**: some USB Wi-Fi chipsets (e.g. Realtek RTL8821CU with `rtw88` driver in
  Parallels Kali) report monitor mode but **fail with `hcxdumptool`** (`failed to arm interface`,
  `driver does not support monitor mode`). In that case use `airodump-ng` instead — it works with the
  same interface. Prefer `airodump-ng ... --output-format pcapng` for radiotap headers.
- **5 GHz / DFS channels may not appear even when 2.4 GHz is visible**: a dual-band router can have
  its 5G radio off, or the VM's USB adapter may not support DFS channels (ch 52–144) requiring radar
  detection. If the target 5G BSSID is "not on air" but its 2.4G counterpart (same router, BSSID
  differs only in last octet) is broadcasting, **capture the 2.4G instead — the PSK is identical**.
  Do not waste time trying to force a 5G capture that the hardware cannot see.
- For manual control with a working driver, use `hcxdumptool -i wlan0 -c <channel>a -w file.pcapng --exitoneapol=3`
  (root required). The `--exitoneapol=3` flag exits on first valid EAPOL M1M2M3; `--exitoneapol=1` exits on PMKID.

**Always verify capture quality before cracking**: run `hcxpcapngtool -o test.22000 capture.cap` in the VM.
If it writes zero hashes, the capture is not crackable — re-capture (longer, or with deauth if a client exists).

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

## Step 5b2 — ask what the user KNOWS, to narrow the attack (MANDATORY before cracking)
> **HARD RULE — never jump from capture straight to `action='start'`.** The moment you have a
> crackable capture (`hash22000_ready: true`), you MUST first (1) ask the clarifying questions
> below, then (2) call `wifi_crack(action='advise', hints={...})`, then (3) show the user its `why`
> + `eta` and get a go-ahead — and only then call `action='start'`. The one exception: the user
> already told you the shape, or explicitly said "just auto / don't ask" — then skip to
> `attack='auto'`. Do not silently pick an attack for them; asking first is the point of this step.

Ask the few clarifying questions that actually change the attack — only the relevant ones, offered
as choices (not free typing). Each answer shrinks the keyspace, often by orders of magnitude:
- **Length** — exact (e.g. 8), a range (8–10), or unknown? (WPA2 is always ≥8.)
- **Characters** — digits only / lowercase only / lower+digits / has UPPER / has symbols / unknown?
- **Structure** — known start (e.g. begins with the network name or a capital), known end (a year,
  `123`), or is it a **phone number** (TH mobile = 10 digits)?
- **Router/ISP brand** (sticker) — to try that vendor's default-key shape first.
- **Context words** — owner/company/street/birth-years — these seed a targeted wordlist.
- Do NOT ask what does not change the attack, and skip a question if the user says "don't know".

Feed the answers to `wifi_crack(action='advise', backend=<pick>, hints={...})`. It returns a concrete
`attack`/`mask`/`mask_charset`/`phase_order`/`words`, a `why`, and the predicted `eta`. Show the
`why` + `eta` to the user; if the ETA is "infeasible", say so and ask for one more narrowing detail
rather than launching. On confirmation, start with exactly those params. If the user knows nothing,
skip straight to `attack='auto'`.

## Step 5c — crack offline
> **HARD RULE — cracking goes through `wifi_crack` ONLY.** Do NOT run `hashcat`, `hcxpcapngtool`,
> or any crack command yourself via `aunda_vm_run`. `aunda_vm_run` always executes INSIDE the Kali
> VM, which has **no GPU/OpenCL** (`hashcat` there fails with "No devices found/left") — so a manual
> crack in the VM cannot work, and it also IGNORES the backend the user picked. The `backend`
> choice (`vm`/`mac`) only takes effect through `wifi_crack`. If the user chose **mac**, you MUST
> call `wifi_crack(backend='mac', ...)` — that copies the capture to the Mac and cracks on its GPU;
> never fall back to `aunda_vm_run hashcat`. Do NOT try to `apt install pocl` to make the VM crack —
> use `backend='mac'` instead.

Run the confirmed plan: `wifi_crack(action='start', backend=<pick>, capture=<capture_22000 or
capture_cap>, essid=<the picked name>, attack=<from advise, or 'auto'>, mask=..., mask_charset=...,
phase_order=..., words=[...])` — passing whatever `advise` returned. Pass the ESSID (and any context
`words`) — they seed the `essid_seed` phase (keys are often the network name/owner + a suffix, e.g.
`Jpn2024`). `attack='auto'` runs the staged plan (wordlist → rules → essid_seed → digits 8/9/10 →
phone_th → vendor → lower/alnum → combinator), stopping at the first hit. It runs detached with no
time cap by default; poll with `wifi_crack(action='status', run_id=..., backend=...)` and stop
anytime with `action='cancel'`. Report the recovered ESSID/password, or that it was not cracked and
which phases ran.

**If `wifi_crack` says "No crackable hash"**: the `.cap` lacks a valid handshake/PMKID. Convert with
`hcxpcapngtool` to confirm, then re-capture (longer passive, or with deauth if authorized).

**If `wifi_crack` returns `state='no_device'`**: hashcat has no compute device on that backend — in
the Kali VM install an OpenCL runtime (`sudo apt install pocl-opencl-icd`), or use `backend='mac'`.

## Optional — where is it?
`wifi_locate(bssid=<chosen>)` geolocates the AP via WiGLE (needs a WiGLE key and the target already
in wifi-scope). Use it only if the user asks where the AP physically is.

## Rules
- Authorized networks only. The scan is passive; the authorization gate is Step 3, and it is the
  user's to approve — you cannot self-authorize a target.
- Pick from the live scan, never a hand-typed MAC (a typed `Name:MAC` is not proof of the BSSID).
- Everything is audited. Capture/deauth stay gated; cracking is offline and runs unprompted.
