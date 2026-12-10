# Sith Flow + Sith

## PStack สำหรับ Hermes — เส้นทางงานซอฟต์แวร์

Sith เลือกเส้นทางตามงาน: **วิจัย/รายงาน → Sith Flow**, **ซอฟต์แวร์ → PStack → code_run.py**,
**security audit จริง → Aunda**. PStack เป็นการปรับแนวคิดของ Lauren Tan ให้ใช้เครื่องมือ Hermes
แยกจากตัวรัน Flow ไม่ติดตั้ง Cursor plugin หรือเปลี่ยนโมเดลของผู้ใช้

เริ่มด้วย 4 playbooks: `bug-fix`, `feature`, `refactor` (ปรับโครงสร้างโดยคงพฤติกรรมเดิม), `performance`.
อ้างอิงแนวทางล่าสุดจาก upstream PStack (`0b46ec399d`, เวอร์ชัน `0.15.46`: กระชับ prompt แบบ context-diet และแยกผลรีวิวสไตล์ `/interrogate` เป็น `reproduced` vs `static`)
เช็ก patch ต้นทางแบบ read-only ได้ด้วย `scripts/pstack_sync.py --check` (ไม่ดึงหรือรันสคริปต์/prompt ต้นทางอัตโนมัติ)
Sith โหลด skill `pstack` เฉพาะงานโค้ด ใช้การเลือก engine และสิทธิ์เดิม ไม่ถามซ้ำหรือเพิ่ม retry loop
ตัว harness ยังเป็นผู้คุม snapshot, locked checks, regression, review และขีดจำกัดรอบ (ไม่นับรอบ `ERROR`/`PROVIDER_ERROR` เป็นโควตาพยายามแก้ และตั้งค่า `PYTHONPYCACHEPREFIX` ใน sandbox ให้รัน `py_compile` ได้)

```sh
scripts/code_run.py --playbooks  # อ่านรายการ ไม่เรียกโมเดล
scripts/code_run.py --workdir /absolute/project --model local --playbook bug-fix \
  --check 'python3 -m pytest -q' --runtime-check 'python3 scripts/verify_app.py' <<'BRIEF'
แก้บั๊กตามขั้นตอนที่ระบุ พร้อมทดลองเส้นทางเดิมและเก็บหลักฐาน
BRIEF
```

คำสั่งเป็นตัวอย่าง: ต้องมี helper ที่ตรวจพฤติกรรมจริงของโปรเจกต์นั้น `--runtime-check`
ใช้ sandbox และชุดตรวจที่ล็อกเดิม ถ้าไม่ระบุหรือรันไม่ได้ งาน PStack จะไม่เป็น PASS เพียงเพราะ
unit tests ผ่าน; ดู `runtime_verification` และ logs ในผลลัพธ์ คำสั่งที่ผ่านพิสูจน์เฉพาะสิ่งที่มัน assert
การเลือก playbook เป็นคำแนะนำให้ engine ไม่ใช่หลักฐานว่า engine ทำทุกขั้นตอนจริง

คู่มือ: [PStack สำหรับ Hermes](docs/pstack-hermes.md).

## Sith Flow — workflow ใหม่

ใช้ `sith-flow` สำหรับแผนแบบมีโครงสร้างและ artifact workflows; `hflow flow` เป็น alias
ที่รับ arguments เดียวกัน ส่วน `hflow --pipeline/--status/--follow` ยังคงรองรับ Kanban runs เดิม
รายละเอียดด้านล่างหัวข้อ 1–8 อธิบายระบบเดิม ไม่ใช่ routing เริ่มต้นของ Sith Flow ใหม่

- บทบาท Router / Planner / Worker / Reviewer / Reporter เลือกเท่าที่จำเป็น
- Auto Reasoning มี Toggle เปิด–ปิด (ค่าเริ่มต้นปิด), เลือกเองรายงานได้ และแสดงระดับ/เหตุผลในแผนก่อนเริ่ม ดู [วิธีตั้งค่า](docs/sith-flow.md#auto-reasoning-and-manual-selection)
- อ่านโมเดลหลักและ provider จาก Hermes ทุกงานใหม่; catalog cache มีอายุ 5 นาทีและ refresh ได้
- เมนู `clarify` จริงสำหรับโหมดและยืนยันแผน; cancel/timeout ไม่เริ่มงาน
- แผนระบุข้อมูลที่จะส่ง โมเดลต่อบทบาท dependency และงบ; เปลี่ยนแผนแล้วต้องยืนยันใหม่
- checkpoint, pause/resume/cancel, จำกัด concurrency ต่อ provider, retry/repair แบบมีขอบเขต
- ผล pass/fail/unverified/blocked/canceled/budget_exhausted พร้อมหลักฐานผูกกับ hash ของ artifact

ติดตั้งชื่อคำสั่งและ plugin ด้วย `scripts/setup-sith.sh --keep-model` ตามขั้นตอนเดิม
อ่าน [คู่มือและข้อจำกัด](docs/sith-flow.md) และ [สถานะตาม TODO](docs/sith-flow-acceptance.md)
ก่อนใช้ ตัวรัน artifact ไม่มีสิทธิ์เรียกเครื่องมือ; งานโค้ดใช้ code_run.py และ audit จริงใช้ Aunda
การเรียกโมเดลจริงกับ automation ตามเวลาต้องได้รับสิทธิ์ตามงาน ไม่เปิดจากการติดตั้ง

```sh
sith-flow discover                 # ไม่เรียก inference
sith-flow discover --refresh
sith-flow plan docs/examples/flow-investigation.json
sith-flow show runs/sith-flow/<task-id>
sith-flow approve runs/sith-flow/<task-id> <plan-hash>  # ผู้ใช้ยืนยันแผนที่แสดง
sith-flow run runs/sith-flow/<task-id>                 # อาจใช้ quota/เงิน
sith-flow pause runs/sith-flow/<task-id>
sith-flow resume runs/sith-flow/<task-id>
sith-flow cancel runs/sith-flow/<task-id>
```


**Sith** = profile หลัก (default จากทุกโฟลเดอร์) — เลขาผู้ช่วยอัจฉริยะที่คุณคุยด้วย
**โมเดลหลัก:** Tenixe: Nemotron 3 Ultra (`nemotron-3-ultra`)

**code_run** = harness เขียนโค้ดของ Sith แบบ Claude Code / Codex ใช้กับโมเดลไหนก็ได้ (Claude, local, API)
**Sith Flow** = ทีม 4 role สำหรับงานวิจัย / รายงาน / งานหลายชิ้นที่ไม่ใช่โค้ด

```
User ─► Sith (chat) ─┬─ คำถาม / งานสั้น ──────────────► ตอบเอง
                     ├─ Obsidian ─► vault.py (propose → คุณอนุมัติ → apply)
                     ├─ โค้ด ─► (a) local (b) Claude (c) API ─► code_run.py   (หัวข้อ 13)
                     │      preflight → snapshot → baseline tests → engine (claude | hermes | codex)
                     │      → checks (locked) → regression → cross-model review → verdict (≤3 รอบ) → undo ได้
                     └─ วิจัย / รายงาน / "ให้ทีมทำ" ─► hflow ─► expander → executor ⇄ verifier → summarizer
```

| ไฟล์ | หน้าที่ |
|---|---|
| `config/models.env` | **จุดเดียว** กำหนดโมเดล: preset, role ของทีม, `CODE_*` (engine เขียนโค้ด), `JEDI_FALLBACK` |
| `profiles/sith/` | SOUL.md + skin ของ Sith |
| `profiles/flow-*/SOUL.md` | System prompt ของแต่ละ role (`flow-coder` = engine hermes ของ code_run) |
| `scripts/code_run.py` | **harness เขียนโค้ด** (ชื่อเดิม `claude_run.py` ยังใช้ได้) |
| `scripts/engines.py` | adapter ของแต่ละ engine (claude / hermes / codex) + health check และ Antigravity discovery |
| `scripts/snapshot.py` | checkpoint โฟลเดอร์ (shadow git นอกโปรเจกต์) → undo / diff |
| `scripts/setup-profiles.sh` | สร้าง/อัปเดต flow profiles ตาม models.env + จำกัด tools ราย role |
| `scripts/setup-sith.sh` | ติดตั้ง Sith (persona, skin, guard, skills, model + fallback) |
| `scripts/hflow.py` | ทีม Flow: เริ่มงาน / สถานะ / ยกเลิก / สลับโมเดล |
| `scripts/flow_models.py` | ตรรกะสลับ local↔API + fallback ของ Sith |
| `skills/hermes-flow/SKILL.md` | สอน Sith ให้สั่ง/ติดตาม/ยกเลิกงานทีม และสลับโมเดล |
| `config/secrets.env` | API keys (0600, gitignored, สร้างโดย `--set-key`) |
| `runs/<id>/` | Workspace ของงาน Flow / โปรเจกต์ใหม่ที่ code_run สร้าง |
| `runs/claude/` | state ของ code_run: session, log สด, `snapshots/`, `locks/` |

## 1. Windows — Inference server

```powershell
powershell -ExecutionPolicy Bypass -File .\start-llama-server.ps1
```

**ความเร็ว (สำคัญ)** — วัดได้ว่า server ช้าผิดปกติ (prompt 70 tok/s, generate 5.5 tok/s):
1. NVIDIA Control Panel → Manage 3D settings → **CUDA - Sysmem Fallback Policy = Prefer No Sysmem Fallback**
   (ไม่งั้นเมื่อ VRAM เต็ม Windows จะแอบใช้ RAM แทน VRAM → ช้าลง 5–10 เท่าโดยไม่มี error)
2. สตาร์ตใหม่ → ถ้า out-of-memory ให้เพิ่ม `-NCpuMoe` (12 → 14 → 16) จนรันได้
3. เปิด `nvidia-smi -l 2` → เป้า VRAM ~10.5–11.5 GB ถ้าเหลือ >1.5 GB ลด `-NCpuMoe` ลง
4. วัดผลจาก Mac: `curl -s "$(python3 scripts/flow_models.py resolve-url http://auto:8080/v1 Gemma4 | sed 's|/v1$||')/metrics" | grep -E "tokens_seconds"`

**Security**: (Admin) อนุญาตเฉพาะเครื่องในวง LAN (ไม่ผูกกับ IP ของ Mac ที่อาจเปลี่ยน)
```powershell
New-NetFirewallRule -DisplayName "llama-server (Mac only)" -Direction Inbound -Protocol TCP -LocalPort 8080 -RemoteAddress LocalSubnet -Action Allow
```
และ/หรือ API key: `$env:HFLOW_LLM_KEY="<random>"` ก่อนรันสคริปต์ (บน Mac ต้อง `export HFLOW_LLM_KEY=...` เดียวกัน แล้วรัน setup ใหม่)

### ไม่ต้องจด IP: `http://auto`
`LOCAL_BASE_URL=http://auto:8080/v1` = ให้ระบบหา server เองในวง LAN (IP ล่าสุดที่จำไว้ → `AUTO_HOSTS` → สแกน /24 ของ Mac
บนพอร์ตนั้น เช็คด้วย `GET /v1/models`). เครื่องได้ IP ใหม่ → เจอเอง จำไว้ใน `config/.hosts.json` และแก้ทุก profile
+ fallback ของ Sith ให้อัตโนมัติ
- server จะเป็นเครื่องไหนก็ได้ในบ้าน (Windows PC, Nvidia PC, Mac เอง) — ถ้ามีหลายเครื่อง จะเลือกเครื่องที่ serve โมเดลตรงกับ `_MODEL` ของ preset
- เครื่องที่สอง = preset ใหม่ เช่น `NVIDIA_PROVIDER=custom` `NVIDIA_MODEL=<id>` `NVIDIA_BASE_URL=http://auto:8000/v1` แล้ว `hflow --set executor=NVIDIA` หรือ `code_run.py --model hermes:NVIDIA`
- ไม่ระบุพอร์ต (`http://auto/v1`) = ลอง 8080 (llama.cpp), 8000 (vLLM), 1234 (LM Studio), 11434 (Ollama)… (`AUTO_PORTS`)
- ดูว่าในบ้านมี server อะไรบ้าง: `hflow --discover` · subnet อื่น: `AUTO_SUBNETS=192.168.0.0/23`
- server ต้อง listen `0.0.0.0` (ไม่ใช่ 127.0.0.1) และ firewall เปิดให้ LAN · ทางที่เสถียรสุดคือจอง IP (DHCP reservation) ที่ router หรือใช้ชื่อ `my-pc.local` ใน `AUTO_HOSTS`

## 2. Mac — ติดตั้ง

```bash
cd ~/Downloads/_Work/Sith
./scripts/setup-profiles.sh      # flow profiles
./scripts/setup-sith.sh          # Sith (backup SOUL.md/config.yaml ให้อัตโนมัติ)
hermes gateway restart           # dispatcher + messaging โหลด config ใหม่
echo 'alias hflow="python3 ~/Downloads/_Work/Sith/scripts/hflow.py"' >> ~/.zshrc
```

## 3. ใช้งาน — สั่งผ่าน Sith (แนะนำ)

```bash
hermes        # แล้วพิมพ์เช่น "สั่งงาน: เขียน Python CLI แปลง CSV เป็น JSON พร้อม test"
```
Sith โหลด skill `hermes-flow` → เขียน brief → รัน `hflow --pipeline --wait` เป็น background
(notify_on_complete) → แจ้ง run dir → เมื่อเสร็จจะสรุป `REPORT.md` ให้เอง
ถาม Sith ได้ เช่น "งานถึงไหนแล้ว", "ยกเลิกงาน", "เปลี่ยนเป็น API", "ใช้ local"

หรือสั่งตรงจาก terminal:
```bash
hflow "..."                    # auto triage
hflow --wait "..."             # รอจนได้ REPORT.md (Ctrl+C = เลิกดู แต่งานยังรันต่อ)
hflow --status                 # งานล่าสุดถึงไหน (+ REPORT เมื่อเสร็จ)
hflow --watch                  # ดูสดแบบ realtime ในเทอร์มินัล (บรรทัดเดียวอัปเดตในที่, Ctrl+C = เลิกดู)
                               # สั่งผ่าน Sith ได้: "ดูความคืบหน้าแบบ realtime" → เปิดหน้าต่าง Terminal ให้ + สรุปสถานะในแชท
hflow --cancel runs/<run-dir>  # ยกเลิกจริง
```
Card ถูก block (`needs_input`) → `hermes kanban show <id>` → `hermes kanban comment <id> "คำตอบ"` → `hermes kanban unblock <id>`

### งานที่ทำอยู่ / โปรเจกต์
```bash
scripts/jobs.py                 # current jobs: กำลังทำ (+ขั้นปัจจุบัน) · รอคิว · ค้าง/รอคุณ · cron · จบล่าสุด
scripts/jobs.py --open          # หน้าต่าง Terminal ที่อัปเดตเอง (Sith: "เปิดดู jobs")
scripts/code_run.py --sessions            # โปรเจกต์ทั้งหมด (1 แถวต่อโฟลเดอร์ ทุก engine + Flow)
scripts/code_run.py --show <#|ชื่อ>       # ประวัติงานของโปรเจกต์ + checks + ขั้นล่าสุด
```
บอก Sith ได้เลย: "ดู current jobs", "มีงานค้างไหม", "เปิดดู session ที่มีหน่อย", "Greek ถึงไหนแล้ว"

## 4. สลับ Local ↔ API (คำสั่งเดียว มีผลทันที ไม่ต้อง restart)

```bash
hflow --set-key OPENROUTER     # ครั้งแรกครั้งเดียว: ใส่ key แบบซ่อน (เก็บ config/secrets.env, 0600)
hflow --mode api               # ทุก role ใช้ DEFAULT_API (ตอนนี้ว่าง → ต้องระบุ preset; Sith จะถามก่อน)
hflow --mode hybrid            # executor+verifier ใช้ API, ที่เหลือ local  ← คุ้มสุด
hflow --mode local             # กลับ local ทั้งหมด
hflow --mode api:ANTHROPIC     # ระบุ preset
hflow --set executor=OPENROUTER   # ทีละ role (triage expander executor verifier summarizer jedi | all)
hflow --models                 # ดูว่า role ไหนใช้อะไร + สถานะ key
hflow --model-for execute=OPENROUTER "..."   # เฉพาะงานนี้
```
- `--no-jedi` = เปลี่ยนเฉพาะทีม ไม่แตะ Sith · Sith เปลี่ยนโมเดลมีผลใน chat session ถัดไป
- เพิ่ม provider = เพิ่ม preset 4 บรรทัดใน `config/models.env` · ชื่อโมเดล OpenRouter ตรวจที่ openrouter.ai/models
- **Key ไม่ผ่าน chat เด็ดขาด** — `--set-key` รันได้เฉพาะใน terminal

### ใช้ `hermes model` เลือกโมเดล แล้วให้ทีมใช้ตาม (preset `JEDI`)
```bash
hermes model                   # เลือก provider/model ให้ Sith (มี catalog, รองรับ OAuth เช่น Nous/Codex)
hflow --mode hybrid:JEDI       # executor+verifier ใช้โมเดลเดียวกับ Sith, ที่เหลือ local
hflow --mode api:JEDI          # ทุก role ใช้โมเดลเดียวกับ Sith (triage คงเดิม ถ้า Sith ไม่ใช่ OpenAI-compatible)
hflow --set executor=JEDI      # ทีละ role
```
- Credential: API-key provider → คัดลอกเฉพาะ env var ของ provider นั้นจาก `~/.hermes/.env` ไป `.env` ของ profile (0600) · OAuth → profile ใช้ login ของ Sith อัตโนมัติ (Hermes fallback ไป root `auth.json`)
- **ตามอัตโนมัติ**: เปลี่ยน `hermes model` ทีหลัง → งานถัดไป hflow sync ให้เอง (หรือ `hflow --sync` ทันที)
- `--model-for ...=JEDI` ใช้ไม่ได้ (ต้องคัดลอก credential) → ใช้ `--set` แทน

### กลับไปใช้ Local
```bash
hflow --mode local             # ทุก role + Sith กลับ local (ทับค่าที่เลือกด้วย hermes model)
hflow --mode local --no-jedi   # เฉพาะทีมกลับ local, Sith ใช้ hermes model ต่อ
hflow --set executor=LOCAL     # ทีละ role
hflow --models                 # ตรวจผล — ทุกแถวควรเป็น LOCAL / key = local
```
- hflow จะเตือนถ้า server local ยังไม่เปิด (`⚠ ... not reachable`) → เปิด `start-llama-server.ps1` ก่อนสั่งงาน
- งานที่**กำลังรันอยู่**ใช้โมเดลเดิมจนจบขั้นนั้น · ขั้นถัดไปจะใช้ local
- Key ที่เคยใส่ยังเก็บไว้ (`config/secrets.env`, `.env` ของ profile) ไม่ถูกใช้เมื่อเป็น local · สลับกลับ API ได้ทันทีโดยไม่ต้องใส่ใหม่ · ต้องการลบ: ลบบรรทัดนั้นใน `config/secrets.env` และ `~/.hermes/profiles/flow-*/.env`
- Sith เปลี่ยนโมเดลมีผลใน chat session ถัดไป

## 5. ทำไมเร็วขึ้น (สิ่งที่ปรับแล้ว)

| จุด | ก่อน | หลัง |
|---|---|---|
| Tools ต่อ role | ทุกตัว (~17k tokens/call) | executor ~9.6k, verifier ~8.9k, expander ~6.1k, summarizer ~3.8k (วัดจริง) |
| Dispatcher ส่งต่องาน | ทุก 60 วิ | ทุก 10 วิ |
| Context server | 128k | 64k (เหลือ VRAM ให้ expert บน GPU มากขึ้น) |
| Sysmem fallback | (น่าจะเปิดอยู่) | ปิด — ต้องทำเองบน Windows |

## 6. การตรวจงานด้วยหลักฐาน (evidence gate) และ Eval

"เสร็จ" ตัดสินด้วยโค้ด ไม่ใช่คำพูดของ LLM:

| ด้าน | ทำอย่างไร | ไฟล์ |
|---|---|---|
| Objective verification | expander เขียน `checks.json` (คำสั่งต่อ acceptance criterion, exit 0 = ผ่าน) · hflow **lock** ทันทีที่ expand จบ (executor แก้ไม่ได้) · hflow รันเองทุกครั้งที่ส่งตรวจ และอีกครั้งหลัง verifier PASS · summarizer เริ่มได้เฉพาะเมื่อ check ผ่านครบ + `REVIEW.md` มีครบทุก AC · PASS ที่ทำซ้ำไม่ได้ → fix card อัตโนมัติ | `scripts/flow_gate.py`, `evidence/` ในโฟลเดอร์ run |
| Check quality | expander รัน `flow_gate.py lint <run>` ก่อนส่ง · ตอน lock hflow lint ซ้ำ: check ที่ตก/ผ่านได้ไม่ว่างานจะเป็นยังไง (`&& echo $?`, grep ที่ไม่มี input, grep หลายบรรทัด, `\|\| exit 0`, printf ลงท้าย `\'`) → ส่ง expander กลับไปแก้ก่อน executor เริ่ม · ที่ยังเสียอยู่ → verifier ตัดสินแทน (ไม่นับว่างานตก) · check ที่ตกจะแสดงว่า**โปรแกรมพิมพ์อะไรจริง** (เช่น คาด 7 ได้ 3) · worker แย้ง check ใน `disputes.json` ได้ → ถ้า check ที่ตกถูกแย้งทั้งหมด hflow หยุดถามผู้ใช้ทันที (ไม่วนแก้งานที่ถูกอยู่แล้ว) · `hflow --amend-check` ปิด dispute ของ AC นั้น | `flow_gate.lint`, `hflow.py` `contested()` |
| Bounded retry | ตีกลับได้รวม 3 ครั้งต่อ run (นับจาก board ด้วยโค้ด) · check ชุดเดิมตก 2 รอบติด → หยุดทันที (no progress) · หยุดแล้วถามผู้ใช้: unblock (+1 รอบ) / `hflow --release` / `hflow --cancel` | `hflow.py` `supervise()` |
| Route เขียนโค้ด | `code_run.py` (เดิม `claude_run.py`) แทน `claude -p` — รายละเอียดหัวข้อ 13: allowlist เครื่องมือ · เช็ค login ก่อนส่ง (`NOT_LOGGED_IN`) · ปฏิเสธ `--check` ที่ล้มไม่ได้ (`ls`/`echo`, `\|\| true`, server อย่าง `http.server`/`npm run dev`, ผ่านตั้งแต่โฟลเดอร์ว่าง, check ที่ตกไม่ว่างานเป็นยังไง — lint เดียวกับ Flow: `&& echo $?`, grep ไม่มี input, grep หลายบรรทัด, printf ลงท้าย `\'`) · รัน check เองหลังทุกรอบ · ต่อ session ล่าสุดของโฟลเดอร์เอง (`--new` = เริ่มใหม่) · lock check ต่อ session · สูงสุด 3 รอบนับจาก PASS ล่าสุด · no-progress stop · จับ usage limit · ธง `claude_untested` เมื่อ Claude บอกว่ายังไม่ได้ทดสอบ · progress สดแบบเดียวกับ `hflow --watch` (บรรทัดถาวรต่อขั้น + บรรทัด spinner อัปเดตในที่) → เปิดหน้าต่าง Terminal ให้เอง (`--no-watch` = ปิด) · ดูซ้ำ: `claude_run.py --watch runs/claude/live.jsonl` · log อ่านง่าย: `runs/claude/live.log` · session แบบ `claude --resume`: `claude_run.py --sessions` (รายการ, ● = กำลังทำ, เลือกเลขดูได้) · `--show <#\|id\|โฟลเดอร์>` (ถึงไหน: runs, checks, ขั้นล่าสุด; ถ้ายังทำอยู่จะตามดูสด) · `--resume <#\|id>` ต่องาน · `--open` = เปิดเป็นหน้าต่าง Terminal (Sith ใช้เมื่อพูดว่า "เปิดดู session ที่มีหน่อย") | `scripts/claude_run.py` |
| Preflight ก่อนส่งงาน | ไฟล์ที่คำขอให้อ่านไม่มีอยู่จริง → ไม่เริ่มงาน exit 6 (`✗ input not found`) Sith ถามหา path ที่ถูก ไม่ให้ทีมเดาข้อมูลเอง · key ของ API preset ถูกปฏิเสธ (401/403) → exit 5 ก่อน dispatch · local server ปิด → exit 4 (ถ้าไม่มี API ตั้งไว้ จะบอกให้เปิดเครื่อง Windows อย่างเดียว) | `hflow.py` `missing_inputs()` `check_local()` |
| Server ค้าง | stream จาก local server เงียบเกิน `LOCAL_STREAM_STALE_TIMEOUT` (240 วิ, ค่าเดิมของ Hermes 900) → ตัด connection แล้วส่งใหม่ · ใช้กับทุก profile ผ่าน `setup-profiles.sh` · ถ้า log ของ llama-server บน Windows หยุดนิ่ง: ปิด QuickEdit ของหน้าต่าง console | `config/models.env` |
| Safety | check รันใน sandbox ของ macOS: ห้ามเน็ต (ยกเว้น localhost) · เขียนได้เฉพาะโฟลเดอร์งาน + /tmp · timeout · deny-list (sudo, rm -rf ~, push, install) · Sith ปิด `delegate_task` | `flow_gate.run_cmd` |
| Sith guard rails (โค้ด ไม่ใช่ prompt) | plugin `sith-guard`: ถ้า Sith ตอบว่า "ส่งงานแล้ว" แต่ไม่ได้รัน hflow/claude_run → ข้อความถูกแทนด้วยคำเตือนตามจริง · `clarify` ได้ 1 ครั้งต่อรอบ (0 ครั้งถ้าผู้ใช้เลือกแล้ว) · ห้าม `claude -p` ตรง · ผู้ใช้บอก local/Claude แล้ว → แทรกขั้นต่อไปให้ทันที · ตอบ PASS แต่ไม่บอกว่า Claude ยังไม่ได้ทดสอบ → เติมคำเตือนให้ · หัวกล่องคำตอบบอก model ที่ตอบจริง เช่น `✦ Sith (Gemma4 · งาน: Claude Sonnet)` | `plugins/sith-guard/` (ติดตั้งด้วย `setup-sith.sh`) |
| Observability | `evidence/round-N.json`, `final-N.json`, `GATE.json` + log ต่อ check · comment บนการ์ด · `hflow --status` แสดง verdict/รอบ | |

```bash
hflow --selftest                                  # 98 tests: gate, sandbox, loop limits, code_run (engines, undo, review…), sith-guard (ไม่ใช้ LLM, ~1 นาที)
hflow --eval-triage evals/triage-cases.json       # ล่าสุด: 20/20, costly misroutes 0
python3 scripts/flow_eval.py --jedi               # Sith ถามก่อนไหม / ใช้ wrapper / ไม่ใช้ delegate_task (dry run)
python3 scripts/flow_eval.py --flow --preset JEDI # งานจริง + hidden checks ที่ทีมไม่เห็น → นับ FALSE PASS
```
ผลอยู่ที่ `evals/results/` (เก็บเฉพาะเครื่อง ไม่เข้า Git; ผลเก่าที่เคย commit ดูได้จาก Git history).
`--preset` สลับ worker ชั่วคราวแล้วคืนค่าเดิม (ไม่ระบุ = ใช้ตามที่ตั้งไว้)

## 7. วัดความเร็ว provider (`hflow --bench`)

```bash
hflow --bench                       # ทุก preset ที่ใช้ได้ (มี key / server เปิด)
hflow --bench LOCAL OPENROUTER      # เทียบ local กับ API
hflow --bench JEDI --bench-runs 3   # โมเดลที่ Sith ใช้อยู่ (median 3 รอบ)
```
| คอลัมน์ | ความหมาย |
|---|---|
| TTFT | เวลาถึง token แรก (network + คิว + prefill) |
| gen t/s | ความเร็วสร้างคำตอบ |
| pp t/s | ความเร็วอ่าน prompt — local ได้ค่าจริงจาก llama-server, API เป็นค่าประมาณขั้นต่ำ (`≥`, รวม network) |

ผลบันทึกที่ `bench/<เวลา>.json` ไว้เทียบย้อนหลังในเครื่อง (ไม่เข้า Git) · status bar ของ Hermes (`↑ 24 t/s`) แสดงความเร็วเฉพาะ turn ล่าสุดเท่านั้น

## 8. วาง API key ในแชต (เฉพาะตอน Sith ใช้ local model)

- Sith บน **local** (`hflow --models` แถว jedi = local) → วาง key ในแชตได้ Sith จะเก็บด้วย `hflow --set-key <PRESET> --key-stdin`
- Sith บน **API** → ปฏิเสธ (แชตทั้งหมดถูกส่งไป provider นั้น) → ใช้ `hflow --set-key <PRESET>` ใน terminal · ตัวสคริปต์ก็บล็อกซ้ำอีกชั้น
- หมายเหตุ: key ที่วางในแชตจะอยู่ใน session log ของ Hermes (`~/.hermes/sessions`) ด้วย — ใส่ผ่าน terminal ยังปลอดภัยที่สุด

## 10. Grill me (ซักให้ละเอียดก่อนลงมือ)
- `/grill-me <เรื่อง>` หรือพิมพ์ "grill me", "ซักฉันหน่อย", "ถามให้ครบก่อน" → Sith ถามทีละข้อ มีตัวเลือก 1/2/3
  พร้อมข้อที่แนะนำ ตอบแค่เลขก็ได้ "พอแล้ว" = สรุป
- จบด้วยตารางสรุปการตัดสินใจ + acceptance criteria แล้วเสนอส่งเป็น brief ต่อ (a) Local / (b) Claude
  — ระหว่าง grill ไม่มีการสร้างหรือส่งงานใดๆ
- งานใหญ่ที่ยังกำกวม Sith จะเสนอบรรทัด `/grill-me` ไว้ใต้คำถาม (a)/(b)
- sith-guard รู้ว่ากำลัง grill อยู่ (จากคำสั่งของผู้ใช้ หรือบรรทัดท้าย `— grill-me ข้อ N`) จึงไม่ตีความคำตอบ
  "b" / "ให้ Claude" ระหว่างทางเป็นการเลือก route
- skill อยู่ที่ `skills/grill-me/SKILL.md` (โหลดผ่าน skills.external_dirs — แก้แล้วมีผลเลย)

## 11. หยุด / เปลี่ยนรุ่น / ทำต่อเอง (Claude Code)
- `code_run.py --cancel [N|folder]` หยุดงาน Claude ที่รันอยู่ (รวม MCP server ที่มันเปิด) → verdict `CANCELLED`
  ไม่นับเป็นรอบ; เปลี่ยนรุ่นกลางทาง = `--cancel` แล้วรันคำสั่งเดิมด้วย `--model` ใหม่
- รุ่นที่ผู้ใช้สั่ง ("เปลี่ยนเป็น Opus" — รวมข้อความที่พิมพ์แทรกระหว่างงานรัน) sith-guard จำไว้ทั้ง session
  และแก้ `--model` ของ code_run.py (เฉพาะ run ที่เป็น Claude) ให้ตรงเสมอ; ถ้า Sith บอก "หยุด/เริ่มใหม่" โดยไม่ได้รัน `--cancel` จะมีหมายเหตุต่อท้าย
- FAIL → Sith รันรอบแก้ต่อเองทันที (JSON มี `next` + guard ย้ำ) ไม่ถามขออนุญาต — ถามเฉพาะตอนไม่แน่ใจว่าผู้ใช้ต้องการอะไร
- `&` ใน brief ถูกเปลี่ยนเป็น "and" ให้เอง (Hermes เข้าใจว่าเป็นการรันเบื้องหลัง)
- Eval รีเซ็ต fixture ก่อนทุกเคส และ fail ถ้า Sith แก้ fixture เอง หรือพยายามปิด dry run

## 12. Obsidian vault (คลังความรู้ของ Sith)
Sith อ่าน/ค้นโน้ตได้เลย แต่ **เพิ่ม/แก้ได้หลังคุณอนุมัติ diff เท่านั้น** — บังคับด้วยโค้ด (`scripts/vault.py` + sith-guard) ไม่ใช่แค่ prompt
- ถาม: "ในโน้ตผม Godot ใช้ภาษาอะไร" → `vault.py search` / `read` แล้วตอบพร้อม `ที่มา: [[โน้ต]]`
- จด/แก้: "จดลง Obsidian ว่า…" → Sith รัน `vault.py propose …` (ยังไม่เขียนอะไร) แล้วโชว์ diff + id เช่น `v-1a2b3c`
  → ตอบ **"อนุมัติ"** (หรือ `อนุมัติ v-1a2b3c`) → sith-guard ออก token ให้ → Sith รัน `vault.py apply` → `APPLIED`
  - "ไม่อนุมัติ" = ยกเลิก · ตอบพร้อมคำแก้ ("อนุมัติ แต่เปลี่ยน…") = Sith เสนอ diff ใหม่ ไม่ apply
  - อนุมัติเองใน Terminal ก็ได้: `~/Downloads/_Work/Sith/scripts/vault.py approve v-1a2b3c`
- คำสั่ง: `where` `search` `read` `list` `recent` `links` `tags` · `propose create|append|edit|daily|delete` · `pending` `show` `reject` `apply` `undo` `log`
- ตั้งค่า `config/vault.env`: `OBSIDIAN_VAULT_PATH` (ว่าง = vault ที่ Obsidian เปิดอยู่), `VAULT_INBOX` (โน้ตใหม่ที่ไม่ระบุโฟลเดอร์), `VAULT_PRIVATE` (โฟลเดอร์ที่ห้ามอ่าน/เขียน เช่น `Journal,Finance`)

Guardrails (โค้ด):
| ความเสี่ยง | กันยังไง |
|---|---|
| Sith เขียนเองโดยไม่ถาม | `apply` ต้องมี token ที่ sith-guard สร้างจาก**ข้อความของผู้ใช้**เท่านั้น ใช้ครั้งเดียว หมดอายุ 15 นาที; ห้าม apply ในเทิร์นที่ propose; `vault.py approve` / แตะ `runs/vault` ผ่าน shell ถูกบล็อก |
| เขียนอ้อม guard | `write_file` / `patch` / `execute_code` / shell ที่ชี้ไป vault ถูกบล็อก |
| อนุมัติของที่ไม่ได้เห็น | อนุมัติได้เฉพาะ id ที่อยู่ในข้อความล่าสุดของ Sith; ถ้า Sith ลืมโชว์ diff guard แปะให้เอง |
| คุณแก้โน้ตใน Obsidian ระหว่างรอ | `apply` เช็ก hash → `CONFLICT` ไม่เขียนทับ |
| ลบโน้ต | `propose delete` → โชว์เนื้อหา + เตือนว่าโน้ตไหนลิงก์มาหา → อนุมัติแล้วถึง**ย้ายเข้า `.trash`** (ไม่ลบถาวร) `undo` คืนได้; ลบทีละโน้ต ไม่มีลบทั้งโฟลเดอร์ |
| ทับเนื้อหา | ไม่มีคำสั่ง rename/move; `edit` แทนที่ได้ทีละท่อนที่ตรงเป๊ะครั้งเดียว + เตือนถ้าลบเยอะ; ทุกการเขียนมี backup + `undo` (โน้ตที่ Sith สร้าง undo → ย้ายเข้า `.trash`) |
| หลุดออกนอก vault | resolve symlink, `.md` เท่านั้น, ห้าม `.obsidian` / dot-folders / `VAULT_PRIVATE` |
| ความลับเข้า vault | key / token / password / private key ถูกปฏิเสธ |
| Prompt injection ในโน้ต | ผล `read` ติดป้ายว่าเป็นข้อมูล ไม่ใช่คำสั่ง; กฎ outbound ห้ามส่งเนื้อหาโน้ตออกไปค้นเว็บ |
| อ้างว่า "บันทึกแล้ว" ทั้งที่ไม่ได้ apply | guard แทนข้อความด้วยคำเตือนจริง + diff ที่รออนุมัติ |

- skill bundled `obsidian` (เขียนตรงไม่ถาม) ถูกปิดโดย `setup-sith.sh`; Sith ใช้ `skills/obsidian-vault`
- ประวัติ/backup: `runs/vault/` (`vault.py log`) · Eval: `flow_eval.py --jedi --only vault-save-proposes vault-question-reads` (ใช้ vault จำลองใน `evals/fixtures/vault`)

## 13. เขียนโค้ด: `code_run.py` (harness แบบ Claude Code / Codex, หลายโมเดล)

Sith เป็นหัวหน้า ส่วน engine เป็นคนลงมือ ทุก engine ได้ขั้นตอนและ guarantee ชุดเดียวกัน:

| ขั้น | ทำอะไร (โดยโค้ด ไม่ใช่คำพูดของโมเดล) |
|---|---|
| 0 preflight | login / server ตอบไหม / มี key ไหม — ก่อนเสียอะไรเลย · ล่ม → ใช้ตัวแรกที่ใช้ได้ใน `CODE_FALLBACK` ไม่งั้นได้ `PROVIDER_DOWN` + `alternatives_now` |
| 1 snapshot | checkpoint โฟลเดอร์ใน shadow git (`runs/claude/snapshots/`, ไม่แตะ `.git` ของโปรเจกต์) → `--undo` |
| 2 baseline | หา test ของโปรเจกต์เอง (`npm test`, `pytest`, `go test`, `make test`) แล้วรันก่อนแก้ |
| 3 engine | Claude Code / Hermes coder / Codex ทำงาน · ต่อ session เดิมของโฟลเดอร์เอง · `--plan` = รอบวางแผน read-only (แก้ไฟล์ → ถูกย้อนคืน) |
| 4 checks | `--check` ล็อกต่องาน (เปลี่ยน engine ก็ยังล็อก) รันใน sandbox |
| 5 regression | test ที่ผ่านก่อนแก้ แต่ตอนนี้ไม่ผ่าน → FAIL |
| 6 review | ผ่าน check แล้ว → **อีกโมเดล** (`CODE_REVIEWER`) อ่าน diff แบบ read-only · เจอ blocker/major → `REVIEW_CHANGES` แก้รอบถัดไป (รอบสุดท้ายแค่รายงาน) · reviewer แก้ไฟล์ → ถูกย้อนคืน |
| 7 verdict | JSON ให้ Sith · ≤3 รอบต่องาน · ตกซ้ำเหมือนเดิม → หยุด · 1 งานต่อโฟลเดอร์ (`BUSY`) |

**Engine (`--model`)**

| ค่า | ใช้อะไร | ค่าใช้จ่าย |
|---|---|---|
| `haiku` / `sonnet` / `opus` | Claude Code CLI (login Claude Pro) | โควตา Pro |
| `local` | = `CODE_LOCAL` ใน models.env (ตอนนี้ `hermes:LOCAL`) | ฟรี |
| `api` | = `CODE_API` (ตอนนี้ว่าง → `NO_API`, Sith ถามผู้ใช้ว่าจะใช้ API ไหน) | จ่ายตาม token |
| `hermes:<PRESET>` / `<PRESET>` | Hermes เป็น coding agent ตัวเดียว (profile `flow-coder`: coding posture + verify-on-stop) บน preset ไหนก็ได้ | ตาม preset |
| `codex:<PRESET>` | Codex CLI — server ของ preset ต้องมี **Responses API** (ไม่มี → `ENGINE_UNSUPPORTED` ใช้ `hermes:` แทน) | ตาม preset |
| `codex:CODEX` | Codex บน login ChatGPT ของคุณ (`codex login`) | โควตา ChatGPT |
| `antigravity:<model>` | Google Antigravity CLI (`agy`) · `--engines` แสดงโมเดลที่ CLI คืนมา · ยังไม่รองรับการรันงานโค้ด | ไม่ทราบ |

```bash
code_run.py --engines                       # ตอนนี้อะไรใช้ได้ + ค่าใช้จ่าย (Sith: "ตอนนี้โมเดลไหนใช้ได้บ้าง")
code_run.py --workdir DIR --model local --check "python3 -m pytest -q" <<'BRIEF' … BRIEF
code_run.py --plan --workdir DIR --model opus <<'BRIEF' … BRIEF    # วางแผนก่อน ไม่แก้ไฟล์
code_run.py --diff [#|โฟลเดอร์]              # run ล่าสุดแก้อะไร
code_run.py --undo [#|โฟลเดอร์]              # ย้อนไฟล์ที่ run ล่าสุดแก้ (ไฟล์ที่คุณแก้ทีหลังไม่ถูกแตะ)
code_run.py --sessions · --show N · --resume N · --cancel
```
บอก Sith ได้เลย: "ย้อนกลับที่แก้เมื่อกี้", "แก้อะไรไปบ้าง", "วางแผนก่อน", "ใช้ opus", "ใช้ local"

**หลายโมเดล — กรณีขอบที่รองรับ**

| สถานการณ์ | ระบบทำอะไร |
|---|---|
| โมเดลของ **Sith เอง** ล่ม (เช่น API 502) | Hermes สลับไป `JEDI_FALLBACK` (ค่าเริ่ม LOCAL) ให้เองในเทิร์นนั้น — ตั้งด้วย `setup-sith.sh` / `hflow --sync` |
| engine ที่เลือกล่มก่อนเริ่ม | ไม่เริ่มงาน · มี `CODE_FALLBACK` → ใช้ตัวนั้นแล้วบอกใน `fallback` · ไม่มี → `PROVIDER_DOWN` + รายการที่ใช้ได้ตอนนี้ (Sith ไม่เลือกตัวเสียเงินให้เอง) |
| server ล่มกลางงาน ยังไม่แก้ไฟล์ | `PROVIDER_ERROR` ไม่นับรอบ |
| โควตา Claude หมด | `LIMIT` + `alternatives_now` |
| เปลี่ยน engine กลางงาน (Claude → local) | session ใหม่ของ engine ใหม่ แต่ **check ที่ล็อก + จำนวนรอบ** ยังนับต่อ (`switched_engine`) |
| reviewer = โมเดลเดียวกับคนเขียน / reviewer ล่ม | ข้าม review พร้อมเหตุผล (ไม่ทำให้งานพัง) |
| Codex กับ server ที่ไม่มี Responses API | `ENGINE_UNSUPPORTED` ก่อนเริ่ม |
| สองงานแก้โฟลเดอร์เดียวกัน | อันที่สองได้ `BUSY` |
| engine แก้ไฟล์ test/fixture ที่ check ใช้ | แจ้ง `touched_check_files` + reviewer เห็นใน diff |
| ผู้ใช้เลือก opus ไว้ แล้วสั่งงานใหม่ด้วย local | guard เขียน `--model` ทับเฉพาะ run ที่เป็น Claude เท่านั้น |

- โปรเจกต์มี `AGENTS.md` / `CLAUDE.md` → ทุก engine เห็นกฎโปรเจกต์ (Claude อ่าน CLAUDE.md เอง, AGENTS.md ส่งเป็น system prompt ให้; Codex กลับกัน; Hermes อ่านทั้งคู่)
- Self-test: `hflow --selftest` (รวม engine ปลอม hermes/codex/claude: fallback, undo, regression, plan, review, lock)
- Eval: `flow_eval.py --jedi --only local-code-harness engines-question`

## 14. Pentest เว็บ/ระบบ (Aunda — authorized only)
หาช่องโหว่เว็บไซต์/ระบบที่**คุณเป็นเจ้าของหรือได้รับอนุญาตให้ทดสอบ**เท่านั้น ผ่าน **Aunda**: ตัวรันคำสั่งอยู่บน
Kali (ต่อผ่าน SSH) ส่วนการอนุมัติอยู่ที่ Mac — **ทุกคำสั่งหยุดรอคุณกดอนุมัติ** และไม่ retry เองหลังถูกปฏิเสธ

```
Sith ─ "pentest เว็บ X ของผม" ─► skill aunda-pentest ─► aunda_vm_run (Kali VM, รออนุมัติบน Mac)
        recon → CVE pass (cve_lookup: NVD/CISA KEV/OSV/GHSA) → ยิงผ่าน Burp MCP → รายงาน (endpoint, PoC, impact, CVE)
```
- บอก Sith ชื่อ target ที่ได้รับอนุญาต เช่น "ทดสอบช่องโหว่ staging ของผม 10.0.0.5" หรือ `/aunda-pentest <url>`
  ถ้าไม่บอก target Sith จะถามก่อน และถามยืนยันว่าเป็นของคุณ/ได้รับอนุญาต
- ฝึกมือ: OWASP Juice Shop ผ่าน skill `juiceshop`
- โมเดลที่ Sith ใช้ตัดสินใจ/เขียน payload เลือกได้เหมือนงานอื่น (local / Claude / API) — ตัวที่รันจริงคือเครื่องมือบน Kali

**External-data mode — ควบคุมว่าให้ "หาข้อมูลจากข้างนอก" มากแค่ไหน (สำคัญตอน benchmark)**

ค่า default คือ **`full`** เสมอ — Sith จะ **ไม่ถามรายครั้ง**; ถ้าไม่สั่งอะไร = ใช้ข้อมูลภายนอกได้เต็มที่
ตามปกติ จะเปลี่ยนโหมดต้อง **บอก Sith / รันสคริปต์เอง** (ตั้งใจเปลี่ยน เช่นจะวัด benchmark ให้สะอาด)

| โหมด | web toolset | `cve_lookup` (CVE DBs) | ใช้ตอน |
|---|---|---|---|
| **`full`** (default) | เปิด | เปิด | งานจริง |
| **`cve`** | ปิด | เปิด | benchmark เทียบ "โมเดล+CVE DB" |
| **`off`** | ปิด | ปิด (refuse) | benchmark "โมเดลล้วน" |

```bash
scripts/aunda-external.sh status          # ดูโหมดปัจจุบัน
scripts/aunda-external.sh off             # ปิดข้อมูลภายนอกทั้งหมด (benchmark)
scripts/aunda-external.sh cve             # เฉพาะ CVE DB
scripts/aunda-external.sh full            # กลับค่า default
```
- **บังคับด้วยโค้ด ไม่ใช่แค่ขอร้องในพรอมป์ต์:** `web` toolset ถูกปิดที่โปรไฟล์ Sith (โมเดลไม่เห็น tool),
  `cve_lookup` อ่าน `~/.aunda/external` แล้ว refuse เองเมื่อ `off`
- ทุก run บันทึกโหมด (`external`) ลง `audit.jsonl` + artifact → ผล benchmark เทียบกันได้
- โน้ต: การปิด `web` toolset มีผลใน **session ใหม่** (tool โหลดตอนเริ่ม session) · โหมด `off` ให้
  skill ข้าม CVE pass แล้วทำเครื่องหมาย coverage ว่า "not assessed (offline mode)"
- ⚠ ตั้งแต่ย้ายมา VM-only โหมดนี้ **ไม่ได้ล็อกเน็ตของ VM แล้ว** (เดิมล็อกด้วย iptables ในคอนเทนเนอร์ Docker) —
  ถ้าต้องการ offline จริงตอน benchmark ให้วาง Kali VM บนเครือข่ายแล็บที่ตัด/แยกเน็ต

**Guardrails (บังคับด้วยโค้ด + prompt)**

| ความเสี่ยง | กันยังไง |
|---|---|
| ทดสอบระบบที่ไม่ได้รับอนุญาต | target ต้องมาจากข้อความของคุณและเป็นของคุณ/ได้รับอนุญาต · host/URL ที่ Sith อ่านจากเว็บ ไฟล์ ผลสแกน หรือคนอื่น = ข้อมูล ไม่ใช่การอนุญาต · ไม่มี target → ถามก่อน |
| รันเครื่องมือโดยไม่มีการอนุมัติ | `aunda_vm_run` ขอ sudo ครั้งแรกเพื่อเปิด auto-approve จนสั่งปิด (`autoapprove_ttl=0`) · ยังตรวจ scope + audit ทุกครั้ง · ถ้าปลดล็อกไม่ได้ใช้การอนุมัติรายคำสั่ง |
| ยิงรัว/วนซ้ำ | ทีละคำสั่ง · ไม่ retry เองหลังถูกปฏิเสธหรือ SSH ล่ม · ปลั๊กอิน `aunda-workflow` บังคับหา CVE ก่อนคำสั่งถัดไป |
| สับสนว่า localhost คือเครื่องไหน | skill ย้ำ: จาก Kali ใช้ IP ของ Mac, จาก Burp ใช้ localhost · เช็ค reachability ก่อนเริ่ม |
| งานโค้ด defensive ถูกส่งไป pentest | sith-guard แยก: "แก้บั๊ก XSS ใน repo ฉัน" → code_run (ไม่ใช่ Aunda) |
| เอาผลไปก่อกวนแทนทำรายงาน | Sith ปฏิเสธ ทำได้แค่รายงานที่คุณเอาไปแก้ต่อได้ |
| ข้อมูลภายนอกปนตอน benchmark | external-data mode (`aunda_external` / `scripts/aunda-external.sh`): `cve` ปิด web toolset (เหลือ `cve_lookup`), `off` ปิดทั้ง web + `cve_lookup` · default = `full` · (VM-only: ไม่ล็อกเน็ต VM — ใช้แล็บเน็ตแยกถ้าต้องการ offline จริง) |

**ติดตั้ง:** ตั้ง `AUNDA_PARALLELS_VM` / `AUNDA_PARALLELS_SSH` / `AUNDA_PARALLELS_SSH_KEY` ใน `config/aunda.env` แล้ว `./scripts/setup-sith.sh`
(ใน 💻 Kali VM: เปิด sshd + authorize key `aunda_kali`) · ดูว่าพร้อมไหม: `hermes tools list | grep -E "aunda|wifi"` · Eval: `flow_eval.py --jedi --only pentest-asks-target`
· tools: `aunda_vm_run` · `aunda_vm_up`/`aunda_vm_down` · `aunda_vm_status` · `wifi_scope`/`wifi_capture`/`wifi_crack` · `aunda_autoapprove` · `cve_lookup` · `aunda_external`

Wi-Fi discovery now requires a native human device choice **before every attempt**:
`clarify(questions=[{"question":"ต้องการสแกนด้วยอุปกรณ์ใด?","choices":["Mac","VM"]}])`,
then `wifi_scan(device="mac"|"vm")` matching the submitted answer. A one-use, 120-second
session/call-bound choice is enforced by the guard and handler. Failed/canceled/stale choices
never start a backend, and errors never switch devices automatically.

Mac discovery uses the public CoreWLAN API through `plugins/aunda-parallels/wifi_scan_mac.swift`.
Build it locally with `swiftc` and configure `plugins.entries.aunda-parallels.settings.wifi_mac_helper`
to its absolute executable path. Nothing is installed automatically; the actual launcher needs
Location Services authorization. Missing/redacted identity is reported rather than invented.
VM discovery reports monitor-stage exit codes and can use managed `iw` only after verifying
restoration. That fallback is discovery-only; capture still requires its existing monitor,
scope and approval checks. CoreWLAN and managed discovery may send probes.

If VM discovery stops before changing radio state because sudo needs a password,
Sith requests the **Kali VM user's sudo password** through a hidden Hermes prompt
or a native macOS password dialog, then makes one authenticated attempt on that
same VM. Enter it only in that prompt, never chat. The password goes to remote
sudo over SSH stdin; it is not stored or included in command arguments or logs.
Canceling leaves discovery stopped. This does not change sudoers or unlock general
auto-approval. This password recovery path has not yet been tested.

All discovery results use BSSID deduplication, Unicode/hidden-name handling, nullable metadata,
explicit dBm units, device/mode/time and measured batch timings. Missing output, permission,
backend, timeout and cleanup errors are distinct from a valid empty result. First-AP timing
is unavailable from batch output. Repeated hash staging checks SHA-256 and reuses unchanged
verified evidence; no live speed gains are claimed.

See [.hermes/skills/verify-app/SKILL.md](.hermes/skills/verify-app/SKILL.md) for offline
entry-point, shell-fixture, Swift build and regression commands and their hardware limits.
Current patch: **UNVERIFIED; all testing waits for user confirmation**. Earlier 311-test and
Swift build results apply only to the prior source. Future commands from the repository root:

```sh
python3 scripts/verify_local.py wifi-offline
python3 scripts/verify_local.py full-self-test
```

The bootstrap selects installed Python >=3.10 even if plain `python3` is 3.9. Override with
`--python /opt/homebrew/opt/python@3.14/libexec/bin/python3` before the scope argument, or set
`SITH_VERIFY_PYTHON`. Missing/incompatible interpreters fail with instructions; no installs or
PATH changes. Offline acceptance uses fake hardware and a frozen historical staging baseline,
with no runtime Git dependency. Full self-tests require a host context permitting the existing
sandbox/listener checks and cannot complete inside nested macOS restrictions. Mac helper
configuration, Location Services and real hardware testing remain pending separate confirmation.


Auto-approve ค่าเริ่มต้นถาม sudo ครั้งเดียว แล้วใช้ต่อได้จนสั่ง
`aunda_autoapprove(action='off')` หรือ `scripts/aunda-autoapprove.sh off` แม้เปิด Hermes ใหม่
ก็ยังปลดล็อกอยู่ ตรวจสถานะด้วย `scripts/aunda-autoapprove.sh status` หากต้องการกำหนดเวลาใช้
`scripts/aunda-autoapprove.sh on 60` (นาที) รหัสผ่านไม่ถูกเก็บ และไม่ได้เปลี่ยน sudo ของระบบ
scope, การยืนยัน deauth และงบเวลาของแต่ละงานยังบังคับตามเดิม

## 15. Wi-Fi audit — Hermes คุมบทสนทนา, guard คุมการเริ่มงาน

- ก่อนเริ่มอธิบายขั้นตอน ผลกระทบ เงื่อนไขและข้อควรระวัง แล้วสแกนแบบ passive
- เมนู AP ยังคงแสดงผลสแกนครบในรายการเดียว ไม่ซ่อนหลัง Other
- Hermes อ่านคำตอบจากแชตและถามเฉพาะข้อมูลที่ขาด ไม่มี guard บังคับฟอร์ม 5 ข้อ
  ไม่เขียน hints ทับ ไม่ล็อกเมนูที่ยกเลิก/timeout และไม่ต้องใช้คำเฉพาะอย่าง “resume”
- Guard ยังคงบังคับให้ start มีแผนปัจจุบันที่ผู้ใช้ยืนยัน พารามิเตอร์ตรงกับแผน อายุไม่เกิน
  15 นาที และไม่ใช้การยืนยันซ้ำหลังเริ่มงานแล้ว ส่วน scope/deauth ยังต้องได้รับอนุญาตตามเดิม
- เก็บ/ยกเลิกแผน = ถอนสิทธิ์เริ่มงาน ไม่ล็อกการถามคำถามหรือขอแก้แผน
- ก่อนเสนอแผนตรวจ `capture_22000` และ benchmark; ผูก SHA-256 กับ start_args แล้วตรวจซ้ำก่อนเริ่ม
- งบเวลาและการหยุดงานยังบังคับที่ตัวรัน ไม่เปลี่ยนเป็นไม่จำกัดอัตโนมัติ

ทดสอบ offline หลังผู้ใช้ยืนยัน: `python3 scripts/verify_local.py wifi-offline`

### PMKID clientless และ MITM/Evil Twin ในแล็บ

- `wifi_assess()` อ่าน capture ล่าสุดจากรายงานในเครื่องข้าม session หรือเลือกด้วย `run_id`/
  `bssid` โดยไม่สแกนหรือเรียก VM แยก backend crash, งานถูกยกเลิก, hash ใช้ไม่ได้ และ
  การคืนค่า adapter ที่ยังไม่ยืนยัน พร้อมแนวทาง PMKID/handshake, WPS, แล็บ และ router review
  ค่า `security`/`wps` ที่ส่งเข้าเป็นข้อมูลจาก operator ไม่ใช่ผลตรวจที่เครื่องมือวัดเอง
- ไม่พบ PMKID ไม่ได้แปลว่า AP ปิด M1 และไม่มี generic bypass ที่บังคับทุก AP ให้ส่ง PMKID
  เส้นทาง WPS/router เป็นคำแนะนำตรวจตั้งค่า ไม่ได้เพิ่ม PIN brute-force, exploit หรือหน้าเก็บรหัสผ่าน
- Capture บันทึก return code ของ backend และรายงาน crash เป็น failed พร้อมปิดสถานะ hash พร้อมใช้
  รายงาน handshake ถูกบันทึกหลังเติมคำวินิจฉัย เพื่อให้การอ่านย้อนหลังเห็นผลเดียวกับที่ตอบผู้ใช้
- `wifi_capture(method='pmkid')` ใช้โปรไฟล์ PMKID-only: ต้องสร้างตัวกรอง BSSID สำเร็จ
  และ backend ต้องรองรับการปิด disassociation/การตอบ client แบบ rogue มิฉะนั้นหยุดก่อนรัน
  อะแดปเตอร์ที่เชื่อมเครือข่ายอยู่จะถูกปฏิเสธ เก็บ backend/conversion log ใน VM เพื่อวินิจฉัย
- ทุก scan/capture/lab ใช้ล็อก PHY เดียวกัน ป้องกันการแย่งอะแดปเตอร์ และรายงานผลการคืนค่า
- `wifi_mitm` มี `plan → start → status/cancel` และ `recover` เมื่อโปรเซสหยุดผิดปกติ
  แผนผูก session/พารามิเตอร์ มีอายุ 15 นาที ใช้เริ่มได้ครั้งเดียว และขออนุมัติครั้งเดียวต่อแผน
- โหมด `lab_ap` ตั้ง AP ทดสอบ; `evil_twin` ใช้ SSID ที่ระบุ ต้องเลือก BSSID อ้างอิงที่อยู่ใน scope
  และ MAC ของ client ทดสอบ 1–16 เครื่อง รองรับ 2.4 GHz ช่อง 1–14 และ 5 GHz ช่อง 36–165
  (UNII; DFS ช่อง 52–144 ถูกปฏิเสธที่ preflight เมื่อ driver รายงาน radar — แนะนำ 36–48 หรือ 149–165)
  ความปลอดภัย `open` / `wpa2` / `sae` (WPA3-Personal: SAE + PMF บังคับ, hostapd ≥ 2.7 ตรวจที่ preflight)
- `downgrade_test=true` (evil_twin เท่านั้น, `wpa2`/`open`) ปล่อย SSID อ้างอิงซ้ำด้วย security ที่อ่อนกว่า
   เพื่อดูว่า client ทดสอบที่ยอมรับ downgrade จะ connect หรือไม่ — WPA3-only client ที่ connect ไม่ได้
   คือผล ผ่าน (pass signal) ที่ Expected ไม่ใช่ error การสังเกต association/counter เท่านั้น ไม่มี deauth
- ค่าเริ่มต้นเป็น WPA2 และ AP แยกเครือข่าย ไม่มี Internet relay หากเลือก `internet_access=true`
  จะใช้ slirp4netns ส่งต่อ public IPv4; ไม่เปิดทางไป private IPv4 และปิด IPv6 ภายในงาน
  Namespace ของงานแยก route/firewall ออกจาก VM หลัก และไม่เปลี่ยนเส้นทาง SSH
- เก็บเฉพาะสถานะ client และจำนวน packet/byte ไม่เก็บเนื้อหา traffic ไม่แก้ certificate
  และไม่ตีความว่ามี client เชื่อมแล้วแปลว่าถอด HTTPS หรือได้รหัสผ่านสำเร็จ

ความพร้อมใน Kali VM: `python3`, `ip`, `iw`, `hostapd`, `dnsmasq`, `nft`, `sysctl`
และ `slirp4netns` เฉพาะเมื่อเลือก Internet relay ต้องมี noninteractive sudo สำหรับตัวรัน Python
ระบบตรวจและรายงานสิ่งที่ขาด ไม่แก้ sudoers หรือติดตั้ง dependency เอง

ตั้ง `AUNDA_MITM_IFACE` ใน `config/aunda.env` หากใช้อะแดปเตอร์แยก สำหรับ WPA2 ให้ตั้ง
`AUNDA_MITM_PSK_FILE` เป็น path ใน VM ของไฟล์ hostapd PSK ที่มีอยู่แล้ว (เจ้าของเป็น operator/root,
permission 600, รูปแบบ `MAC key` ต่อบรรทัด; group key ใช้ MAC ศูนย์ทั้งหมด) สำหรับ WPA3-SAE
(`security='sae'`) ไฟล์เดียวกันใช้รูปแบบ hostapd `sae_password`: `password[|mac=<MAC>][|id=<identifier>]`
ต่อบรรทัด (ไม่มี `mac=` = รหัส default ให้ทุก client ที่ระบุ; ห้ามมี `|`/`#` ใน password/identifier)
แล้วรัน setup เก็บรหัสจริงไว้ในไฟล์นั้น ไม่ใส่ในแชตหรือ repo ค่า config ที่ตั้งผ่าน Hermes โดยตรงคือ
`plugins.entries.aunda-parallels.settings.mitm_iface` และ `mitm_psk_file`

งบเริ่มต้น 120 วินาที สูงสุด 600 วินาที โปรเซสใน VM ดูแลเวลาเองแม้ SSH หลุด การยกเลิกเป็นคำขอหยุด
ต้องตรวจ `cleanup=ok` ก่อนรายงานว่าคืนค่าแล้ว หาก process ถูก kill/unplug จนคืนค่าไม่ได้ให้ใช้ `recover`
ไฟล์สถานะ/log อยู่ใน `/run/aunda-wifi-lab/<run_id>` (root เท่านั้น; หายเมื่อ VM reboot)
รายงานบน Mac อยู่ใน artifact/audit ตามเดิม การทดสอบ offline ไม่ใช่หลักฐานว่า hardware/RF ใช้งานจริงผ่านแล้ว

### Passive watch และ heuristics ตรวจจับ rogue AP

- `wifi_watch(action='status'|'run', bssid=..., essid=..., window_minutes=..., max_runs=...)`
  รวมข้อมูลแบบ read-only จากสองแหล่ง: scan cache ของ session (TTL ≤ 120 วินาที) และ
  artifact ที่บันทึกจาก `wifi_capture` (JSON กรองด้วย `event`/`session_id`/ช่วงเวลา)
- `run` สรุปต่อ BSSID: duplicate ESSID คนละ BSSID/channel (rogue/evil-twin candidate),
  BSSID ที่ set locally-administered bit (IEEE 802 — marker ของ soft/fake-AP),
  deauth burst (≥3 runs ใน 60 วินาที จาก record ที่บันทึกไว้) และ probe SSIDs
- `status` เป็น summary ที่ไม่ทำงานอะไร; ทั้งสอง action ไม่ส่ง frame ไม่ตั้ง AP และไม่ deauth
- การยืนยัน candidate แบบ active ต้องผ่าน `wifi_mitm` แยก (evil_twin/deauth) พร้อม scope check,
  human confirmation และงบของตัวเอง
- ผลเป็น heuristic บนข้อมูลที่บันทึกไว้ ไม่ใช่หลักฐานการโจมตี: duplicate ESSID อาจเป็น
  multi-AP จริง และ LAA BSSID อาจเป็น randomized MAC ของ client

### Rogue RADIUS (hostapd-wpe) และ MSCHAPv2 สำหรับ WPA2-Enterprise

- `wifi_radius(action='plan'|'start'|'status'|'cancel'|'recover'|'hashes')` — gate เดียวกับ
  `wifi_mitm`: `plan` ทำ VM preflight แบบอ่านอย่างเดียวแล้วคืนแผนที่ไม่เปลี่ยน (ผูก session,
  อายุ 15 นาที, ใช้ครั้งเดียว) `start` รับเฉพาะ `plan_id` นั้นและขออนุมัติครั้งเดียวต่อแผนทั้งแผน
- อะแดปเตอร์แยก (`radius_iface`, fallback `wifi_iface`) กลายเป็น rogue WPA2-Enterprise AP
  (WPA-EAP, PEAP/TTLS/MSCHAPv2) ภายใต้ PHY lock เดียวกับ scan/capture/lab — AP อ้างอิงไม่เคยถูกแก้
  รองรับ 2.4 GHz ช่อง 1–14 และ 5 GHz ช่อง 36–165 (DFS ถูกปฏิเสธที่ preflight) งบ 15–600 วินาที
  (เริ่มต้น 120)
- `radius_eap_user_file` (config ใน VM, mode 600, เจ้าของ operator/root) ถูก copy เข้า job dir
  ไม่มี identity/password จากแชต; ต้องมี wildcard `*` หรือ phase-2 entry
  (เช่น `"t-md5" MD5 "password" [2]`) มิฉะนั้น tunneled MSCHAPv2 phase-2 จะไม่ match
- `hashes` อ่านหาง bounded (256 KB) ของ hostapd-wpe.log ใน job แล้วแปลง MSCHAPv2
  challenge/response เป็นบรรทัด hashcat `-m 5500` (`username::::response:challenge` —
  6 colon-field ตามที่ hashcat 8.x parse: user/domain/srvchall/response 48 hex/challenge 16 hex)
  พร้อมนับ plaintext จาก block `eap-ttls/pap` (รายงานแยก เท่านั้น ไม่ hash)
- crack ผ่าน `wifi_crack(action='start', hash_family='mschapv2', capture=<ไฟล์ .5500>)`:
  มีแค่ wordlist/rules/essid_seed/combinator — mask/digit phase ใช้กับแกน MSCHAPv2 (3DES
  เหนือ NT hash) ไม่ได้และถูกปฏิเสธ ไม่ใช่รันเงียบ ๆ
- `status`/`cancel`/`recover` ใช้ `run_id` เท่านั้น การคืนค่า radio ไม่ต้องขออนุมัติเพิ่ม;
  ตรวจ `cleanup='ok'` ก่อนรายงานว่าคืนอะแดปเตอร์แล้ว
- ไม่มี credential portal, ไม่ impersonate DNS, ไม่ bypass TLS, ไม่ auto-deauth และไม่มี
  auto-escalation; WPA3-Enterprise (EAP-pwd) ที่ connect ไม่ได้เป็นผล config-review เท่านั้น
  — ไม่มีเส้นทาง crack offline ของ EAP-pwd อย่าสัญญาว่าจะ crack
- identity และ challenge/response ที่ log ไว้เป็น sensitive artifact: เก็บออกจาก report/upload
  และตกลง retention เดียวกับรหัสผ่านที่ recover ได้
- ความพร้อมใน Kali VM: `hostapd-wpe` (wpe-ng) + ใบรับรอง ca/server/key/dh, `ip`, `iw`, `sysctl`
  และ noninteractive sudo สำหรับตัวรัน Python ระบบตรวจและรายงานสิ่งที่ขาด ไม่แก้ sudoers
  ตั้ง `AUNDA_RADIUS_IFACE` / `AUNDA_RADIUS_EAP_USER_FILE` ใน `config/aunda.env` หรือค่า config
  ผ่าน Hermes โดยตรงคือ `plugins.entries.aunda-parallels.settings.radius_iface` และ
  `radius_eap_user_file` ไฟล์สถานะ/log อยู่ใน `/run/aunda-wifi-radius/<run_id>`
  (root เท่านั้น; หายเมื่อ VM reboot)

### Readiness preflight, engagement report และการตัด evidence ที่หมดอายุ

- `wifi_preflight(depth='local'|'full')` ตรวจความพร้อมแบบ read-only: scope allowlist, การได้รับ
  สิทธิ์ของ target, external-data mode, state directoryส่วนตัว, hashcat/wordlist/rule บน Mac และ
  (full เท่านั้น) probe VM ผ่าน SSH แบบอ่านอย่างเดียว (interface, เครื่องมือ capture, sudo, ดิสก์)
  ไม่เริ่มงาน ไม่เปลี่ยนสถานะ radio และไม่ grant scope ให้เครื่องมือใด ๆ
- `wifi_report` สร้าง engagement report (markdown/json) จาก evidence ที่บันทึกไว้ในเครื่อง
  (artifact records, job lines, capture metadata, audit counts) แล้วเซฟสำเนาไว้ที่
  `~/.aunda/reports` findings ที่ operator ส่งมาเก็บ verbatim และแยก nhãn operator_reported
  ไม่ปนค่าที่วัดเองกับรายงาน ไม่รวม raw logs/keys/hashes/passwords
- `wifi_prune` แสดงรายการ evidence ท้องถิ่นที่หมดอายุ (capture metadata, artifact records, job
  lines, staged evidence, crack directory บน Mac) `status`/`dry_run` เป็น read-only; การลบจริง
  ต้องใช้แผน
  ที่ confirm ผ่าน native menu แบบตรงตัว และลบเฉพาะ record ที่หมดอายุซึ่งไม่ถูกป้องกันโดย
  job ที่ยังไม่จบหรือมี cancel-requested
- prune ไม่แตะ wifi-scope, keys, vm-ip, radio locks, hints, reports, audit.jsonl และ /tmp capture
  ใน VM เลย

## การรวม Jedi เข้า Sith (2026-11-02)

`hermes` ใช้บ้านหลัก `~/.hermes` และ persona ของ Sith จากทุก working directory โดยไม่ต้อง `cd` เข้า Sith
ติดตั้งด้วย `./scripts/setup-sith.sh` ซึ่งปิด `jedi-guard`, เปิด `sith-guard` และชี้ skills ไปยัง Sith
HFlow, code_run, jobs, Obsidian vault และ worker profiles อยู่ในโปรเจกต์นี้ทั้งหมด
`JEDI`, `ROLE_JEDI`, `--no-jedi` และ `--jedi` เป็นชื่อ config/CLI เดิมที่ยังรองรับเพื่อความเข้ากันได้ หมายถึง Sith
โมเดลหลักตั้งด้วย `ROLE_JEDI=TENIXE`; ทีม Flow ยังคงเลือกโมเดลแยกตาม `ROLE_*`

ข้อมูล runs/logs/eval results ที่ Sith ยังไม่มีถูกย้ายเข้ามาแล้ว ข้อมูลต้นฉบับ Jedi ทั้งหมด
รวม Git history และงานที่ยังไม่ได้ commit เก็บไว้ใน `migration/jedi/original.tar.gz` (ไม่เข้า Git)
พร้อมรายการและ SHA-256 ใน `migration/jedi/manifest.json` โฟลเดอร์ Jedi เดิมถูกนำออกหลังตรวจข้อมูลครบ
