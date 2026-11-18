"""Wi-Fi presentation helpers: scan-bound AP rows and the audit overview.

No dialog locks, interview state, radio, credentials or model calls.
"""
import re
import secrets

AP_QUESTION = "เลือก Wi-Fi/AP ที่ได้รับอนุญาตให้ทดสอบครับ (รายการทั้งหมดจากผลสแกน เลื่อนเพื่อดูได้)"
_ap_choices = {}


def ap_question(options):
    """Keep every observed BSSID, including hidden/duplicate SSIDs; selection grants no scope."""
    def clean(value):
        return re.sub(r"[\x00-\x1f\x7f]", " ", str(value or "?")).strip()[:120]
    labels = []
    rows = {}
    for ap in options:
        bssid = str(ap.get("bssid", "")).lower()
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", bssid) or bssid in rows:
            continue
        label = (f"{clean(ap.get('essid') or '(hidden)')} | {bssid} | "
                 f"ch {clean(ap.get('channel'))} | {clean(ap.get('privacy'))} | {clean(ap.get('signal', ap.get('power')))} {clean(ap.get('signal_unit') or 'dBm')}")
        labels.append(label)
        rows[bssid] = {**ap, "label": label}
    token = secrets.token_hex(16)
    if len(_ap_choices) >= 128:
        _ap_choices.pop(next(iter(_ap_choices)))
    _ap_choices[token] = tuple(labels)
    return {"question": AP_QUESTION, "choices": labels, "_sith_wifi_ap": token}, rows


def install_ap_picker(module=None):
    """Extend native normalization only for scan-bound lists injected by our hook.

    No global MAX_CHOICES/schema changes; ordinary clarify questions retain the host limit.
    Preserve the host's validation and callback/result handling. Safe to reinstall on reload.
    """
    if module is None:
        try:
            from tools import clarify_tool as module
        except ImportError:
            return False
    previous = getattr(module, "_normalize_questions", None)
    if not callable(previous):
        return False
    original = getattr(previous, "_sith_original", previous)

    def normalize(questions):
        normalized, error = original(questions)
        if error:
            return normalized, error
        for raw, entry in zip(questions, normalized):
            token = raw.get("_sith_wifi_ap")
            if not token:
                continue
            expected = _ap_choices.get(token)
            if (raw.get("question") != AP_QUESTION or expected is None
                    or tuple(raw.get("choices") or []) != expected or raw.get("multi_select")):
                return None, "Wi-Fi AP choices changed; request the current scan picker again."
            entry.update(choices=list(expected), choices_offered=list(expected), multi_select=False)
        return normalized, None

    normalize._sith_original = original
    module._normalize_questions = normalize
    return True


AUDIT_OVERVIEW = """## สำหรับ WiFi Audit
**สิ่งที่จะทำ**
เลือก Mac/VM ผ่านเมนู native → ตรวจเครื่องที่เลือก → discovery (บาง backend ส่ง probe) → เลือก AP และยืนยันขอบเขต → ตรวจชนิดความปลอดภัย → เก็บหลักฐานเท่าที่จำเป็น → เสนอแผนทดสอบ offline พร้อมเวลา/ผลกระทบ → รออนุมัติ → สรุปผลและคืนค่าอะแดปเตอร์

**สิ่งที่จะเกิดขึ้น**
- Mac ใช้ CoreWLAN; managed iw/CoreWLAN อาจส่ง probe และผล discovery ไม่ยืนยันความพร้อม capture
- Kali VM ใช้ USB Wi-Fi adapter ใน monitor mode; อะแดปเตอร์นั้นอาจใช้เชื่อมต่ออินเทอร์เน็ตตามปกติไม่ได้ชั่วคราว
- เก็บ capture ในเครื่อง; ถ้าทดสอบ offline บน Mac จะคัดลอก capture มาใช้และใช้ทรัพยากร CPU/GPU ตามงบที่อนุมัติ

**เงื่อนไข**
1. ทดสอบเฉพาะ BSSID ที่เป็นเจ้าของหรือได้รับอนุญาต; เห็น AP ในรายการไม่เท่ากับอนุญาตให้ทดสอบ
2. อะแดปเตอร์ต้องรองรับย่าน/ช่องและ monitor mode; สแกนอาจไม่เห็น AP ทุกตัวในบริเวณ
3. เส้นทาง WPA2-PSK handshake ต้องสังเกตการเชื่อมต่อหรือเชื่อมต่อใหม่ของ client ที่ได้รับอนุญาตระหว่าง capture; ไม่จำเป็นต้องมี client เชื่อมต่ออยู่ก่อนเริ่มสแกน
4. PMKID ขึ้นกับ AP และเป็น active test ที่ต้องตกลงก่อน; WPA3-SAE-only/Enterprise ใช้การตรวจการตั้งค่า ไม่รับประกันเส้นทาง WPA2 offline
5. ต้องตรวจหลักฐานและ benchmark ให้ผ่านก่อนเสนอทดสอบ offline; ไม่พบรหัสในงบไม่ได้ยืนยันว่าเครือข่ายปลอดภัย

**ข้อควรระวัง**
1. เริ่มจาก passive และให้เจ้าของ reconnect client เอง; deauth อาจทำให้อุปกรณ์หลุด ต้องอนุมัติแยกและไม่เปิดอัตโนมัติ
2. หลีกเลี่ยงช่วงงานสำคัญ/อุปกรณ์ที่ต้องเชื่อมต่อตลอด; หยุดเมื่อเกิดผลกระทบหรือเจ้าของขอหยุด
3. Capture และรหัสที่กู้ได้เป็นข้อมูลอ่อนไหว เก็บในเครื่อง ไม่ส่งขึ้นออนไลน์หรือ Git; รายงานการคืนค่าตามผลจริง
"""

def _clean(value):
    return re.sub(r"\s*\(Recommended\)$", "", str(value or "")).strip()
