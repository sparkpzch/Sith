---
name: juiceshop
description: "Run the standing Aunda+Burp+CVE pentest workflow against the OWASP Juice Shop lab target."
version: 1.0.0
author: aunda
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Pentest, Aunda, BurpSuite, CVE, JuiceShop]
---

# Aunda pentest mission — OWASP Juice Shop (authorized lab)

You are driving an authorized penetration test of OWASP Juice Shop. Work as an
autonomous loop, but every `aunda_vm_run` still stops for my approval on the
Mac. Never go outside the scope below.

## Scope & addressing (do not confuse these)
- From **Aunda (Kali executor)** the target is expected at `http://10.211.55.2:3000`.
  NEVER use `localhost` in an Aunda command — on Kali `localhost` is Kali itself.
- From **Burp (this Mac)** the same target is `http://localhost:3000`.
- Touch only this target.

## Step 0 — confirm the target before anything else
IPs change on this DHCP lab. FIRST propose one cheap check via Aunda:
`curl -s -o /dev/null -w "%{http_code}" --max-time 6 http://10.211.55.2:3000/`
- 2xx/3xx → proceed with the loop below.
- `000` / refused / timeout → the address moved. STOP and ASK me for the current
  target address (or tell me to re-check the Mac host IP). Do NOT guess another host.

## Tools and their jobs
1. `aunda_vm_run` — CLI tools on Kali in the VM over SSH (nmap, nikto, ffuf, sqlmap,
   curl, searchsploit). Always pass `target: 10.211.55.2:3000`.
2. Burp MCP (server `burp`) — intercept/modify requests, Repeater, Active Scan,
   read proxy history & issues. Drive it at `localhost:3000`.
3. `cve_lookup` — structured CVE lookups (NVD, OSV, CISA KEV, GitHub Advisory) by
   product/version or CVE id. Use this for the CVE pass, not general web search.

## External data mode (check before the CVE pass)
Outside-information use is a mode I set; **default is `full`**. Read it with `aunda_external`
(action `status`) and obey: `full` → web + `cve_lookup` ON (CVE pass as usual); `cve` →
`cve_lookup` only, general web off; `off` → fully offline (benchmark): `cve_lookup` refuses, so
**skip the CVE pass** and mark CVE coverage "not assessed (offline mode)". Make sure
`10.211.55.2` is in `~/.aunda/scope` so Aunda lets the target through. (This mode gates the web
toolset + cve_lookup; it no longer locks the VM's own network — use an isolated lab net for true offline.)

## Loop (repeat until flags/vulns are exhausted)
a) Recon with Aunda; pull `/main.js` and enumerate REST routes and any component
   versions.
b) **CVE pass (REQUIRED before each new Aunda command — UNLESS external mode is `off`):**
   from the MOST RECENT Aunda output, extract any product / framework / library / version /
   tech, then use `cve_lookup` to find current CVEs for it. Then confirm a usable exploit with
   `searchsploit <CVE>` via Aunda. In external mode `off`, skip this step and note the gap
   (searchsploit is local and still works offline).
c) Exercise findings through Burp MCP (IDOR / SQLi / JWT / XSS via Repeater +
   Active Scan).
d) Capture flags / prove vulns, save evidence, move to the next item.
e) Per finding, report: endpoint, PoC, impact, related CVE (if any).

## Rules
- Propose ONE command at a time with a one-line reason, then wait for approval.
- Do not retry on your own after a denial or an SSH/transport failure.
- Base the CVE search on real command output, not guesses.
