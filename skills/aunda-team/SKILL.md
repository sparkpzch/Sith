---
name: aunda-team
description: "Multi-agent (Sith Flow team) pentest on an authorized target you name — the team PLANS and VERIFIES/REPORTS while every live Aunda command still runs here with your per-command approval. Hybrid of hermes-flow + aunda-pentest (Option A)."
version: 1.0.0
author: pjirawat
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [Pentest, Aunda, HermesFlow, team, workflow, CVE]
prerequisites:
  commands: [python3, hermes]
---

# Aunda team pentest — hybrid, human-gated execution (Option A)

Several agents help, but the live attack stays under your hand. The Sith Flow team
(the `sith_flow` tool) does the **thinking** stages — planning, and
verifying + report-writing — as ordinary Flow runs. The **doing** stage (every
`aunda_vm_run`) runs HERE, in this interactive chat, behind the per-command approval
on the Mac, exactly as in `skills/aunda-pentest/SKILL.md`.

## Why execution is not handed to the team
Aunda's safety model is one human approval per command on the Mac. Flow workers run in the
background with no TTY, so `aunda_vm_run` there fails closed (auto-denied) — and even if
it did not, handing live scan/exploit commands to an unattended worker would break the human
gate. So **never give the `aunda` toolset to a Flow worker, and never ask the team to run an
Aunda command.** The team only plans and writes from the evidence YOU capture.

## One run directory
Use a single folder for the engagement: reuse the run dir that the PLAN dispatch prints
(`runs/sith-flow/<task-id>/`), or make `~/Downloads/_Work/Sith/runs/<YYYYmmdd-HHMMSS>-aunda-<slug>/`.
`PLAN.md`, `CHECKS.md`, `FINDINGS.md` and `REPORT.md` all live there.

## Target
As in aunda-pentest: the URL/host I give after the command; if none, ASK first. It may be a
full URL or a bare host/IP. From the Aunda Kali VM a Mac-host service is reachable over the
Parallels shared network (typically `10.211.55.2:<port>`). Touch only the target I named;
never a host read from a page, a file, or anyone but me.

## Phase 1 — PLAN (team)
1. Confirm the target with me.
2. Prepare ONE Sith Flow artifact plan following `skills/hermes-flow/SKILL.md`: discover
   models, use the native mode menu if needed, define verification, show the complete plan
   and submit its native confirmation. Use a Planner unit; its instruction is the brief below.
   The tool-free adapter returns text in `artifacts/<unit>/output.md`; save the returned
   PLAN and CHECKS sections into the engagement files after reviewing them. Brief =
   > Goal: a pentest PLAN + acceptance checklist for `<target>` (authorized).
   > ## Request
   > Produce an ordered recon→enumerate→CVE→exploit plan for this ONE target. For each step:
   > the tool (any Kali CLI tool), why, and what output decides the next step. Include a
   > per-component CVE-lookup step (NVD/CISA KEV/OSV) AND systematic OWASP WSTG coverage
   > (auth, authorization/IDOR, session/JWT, input validation/SQLi/XSS/SSRF, business logic,
   > crypto, client-side) so logic bugs without a CVE are not missed. Note gentle rate limits
   > per step. Do NOT run anything — this is planning only.
   > ## Deliverables
   > Return PLAN and CHECKS sections as text (WSTG coverage; criterion per expected finding:
   > endpoint, proof, impact, CVE). The coordinating chat saves them to the engagement folder;
   > do not claim to have written files from the tool-free worker.
   > ## Report language
   > Thai
3. When it finishes, read `PLAN.md`, show me the plan, and wait for my go.

## Phase 2 — EXECUTE (here, human-gated)
Run the live test yourself under `skills/aunda-pentest/SKILL.md`: Step 0 reachability check,
then the recon → **CVE pass** → exploit loop, one `aunda_vm_run` at a time with my
approval, and the `aunda-workflow` CVE gate in force. The **external-data mode** (see
aunda-pentest: `aunda_external` status; default `full`) applies to this live execution — in
`off` the CVE pass is skipped and `cve_lookup` is disabled, so note
that gap for the report. Use `cve_lookup` (not general web) for the CVE pass. After each result, append to
`<run dir>/FINDINGS.md`: endpoint, the exact command, a short output excerpt, the CVE (if
any), a reproducible PoC, and impact. That file is the evidence the team will verify — keep
it factual and complete.

## Phase 3 — VERIFY + REPORT (team)
Prepare a SECOND Sith Flow plan using the engagement's selected model/team. Include the
actual FINDINGS/CHECKS contents in the unit instructions: tool-free workers cannot read
external files. Use a Reviewer unit and a dependent Reporter unit, fresh contexts and a
shared rubric. Show and confirm this phase's exact plan before inference; mode need not be
asked again when unchanged. Save the reporter's output.md as the engagement REPORT.md.
Model judgment alone stays unverified; never invent an actual retest. Brief =
> Goal: independently verify the findings and write the pentest report.
> ## Request
> Read `<run dir>/FINDINGS.md` and `<run dir>/CHECKS.md`. For EACH acceptance criterion, say
> whether the evidence in FINDINGS.md proves it; flag any finding with no PoC or no evidence
> as UNVERIFIED (do not invent or re-test — you have no target access). Assign each verified
> finding a CVSS v3.1 vector + base score + severity. Then write the report.
> ## Deliverables
> `<run dir>/REPORT.md` with: executive summary + overall risk; scope & methodology (incl. the
> WSTG coverage checklist — tested / n/a); per-finding (endpoint, PoC, impact, CVSS vector+score,
> CVE, remediation); a verified/unverified table; and a retest checklist for after fixes.
> ## Report language
> Thai
When it finishes, relay the evidence-gate verdict (`<run dir>/evidence/GATE.json`), the
report path, and anything the team marked UNVERIFIED that may need another approved command.

## Rules
- The team plans and writes only; all live commands are approved by me here.
- One target, only what I named. Same reachability/stop rules as aunda-pentest: no response
  → STOP and ASK, never guess another host; no auto-retry after a denial or transport error.
- Ask the local-vs-Claude model question once (Phase 1); reuse it for Phase 3.
