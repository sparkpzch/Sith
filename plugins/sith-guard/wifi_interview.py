"""Pure, bounded Wi-Fi questionnaire state. Human answers arrive via Hermes clarify forms.

No radio, credentials, files or model calls. Four visible choices maximum; Hermes supplies Other.
"""
import re

UNKNOWN = "ไม่ทราบ"
FIELDS = ("length", "charset", "prefix", "suffix", "budget")
QUESTIONS = {
    "length": {"question": "รหัสผ่าน Wi-Fi มีกี่ตัวครับ? ถ้าเป็นช่วงหรือค่าอื่น เลือก Other เพื่อระบุได้",
               "choices": [UNKNOWN, "8 ตัว", "9 ตัว", "10 ตัว"]},
    "charset": {"question": "รหัสผ่าน Wi-Fi ใช้อักขระประเภทไหนครับ? เลือกได้หลายข้อ; ถ้าไม่ทราบให้เลือกไม่ทราบอย่างเดียว",
                "choices": [UNKNOWN, "ตัวเลข 0–9", "ตัวอักษร a–z/A–Z", "สัญลักษณ์"], "multi_select": True},
    "prefix": {"question": "จำส่วนต้นของรหัสผ่าน Wi-Fi ได้ไหมครับ? เลือก Other เพื่อพิมพ์เฉพาะส่วนที่จำได้ ไม่ต้องใส่รหัสเต็ม",
               "choices": [UNKNOWN]},
    "suffix": {"question": "จำส่วนท้ายของรหัสผ่าน Wi-Fi ได้ไหมครับ? เลือก Other เพื่อพิมพ์เฉพาะส่วนที่จำได้ ไม่ต้องใส่รหัสเต็ม",
               "choices": [UNKNOWN]},
    "budget": {"question": "ให้ทดสอบ Wi-Fi รอบแรกนานเท่าไรครับ? ถ้าข้ามจะเสนอ 30 นาทีในแผนให้ตรวจอีกครั้ง",
               "choices": ["30 นาที", "15 นาที", "1 ชั่วโมง", "ไม่จำกัดเวลา"]},
}
_CHARSETS = {"ตัวเลข 0–9": ["digit"], "ตัวอักษร a–z/A–Z": ["lower", "upper"],
             "สัญลักษณ์": ["symbol"], "ตัวเลขล้วน": ["digit"],
             "ตัวพิมพ์เล็ก": ["lower"], "ตัวพิมพ์ใหญ่": ["upper"],
             "ตัวพิมพ์เล็กและตัวเลข": ["lower", "digit"]}


def new():
    return {"answers": {}, "waiting": [], "paused": False, "error": ""}


def _clean(value):
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return re.sub(r"\s*\(Recommended\)$", "", str(value or "")).strip()


def _unknown(value):
    return not value or bool(re.fullmatch(r"ไม่ทราบ|ไม่รู้(?:ครับ|ค่ะ)?|จำไม่ได้(?:ครับ|ค่ะ)?|unknown|skip|ข้าม", str(value), re.I))


def parse(key, raw):
    value = _clean(raw)
    if raw is None or _unknown(value):
        return None
    if key == "length":
        match = re.fullmatch(r"(\d+)(?:\s*[-–ถึง]+\s*(\d+))?\s*(?:ตัว|หลัก|อักขระ)?", value)
        if not match:
            raise ValueError("ระบุความยาวเป็นจำนวนหรือช่วง เช่น 8 หรือ 8-12 หรือเลือกไม่ทราบครับ")
        lo, hi = int(match[1]), int(match[2] or match[1])
        if not 8 <= lo <= hi <= 63:
            raise ValueError("ความยาวต้องอยู่ระหว่าง 8–63; กรุณาตรวจข้อมูลหรือเลือกไม่ทราบครับ")
        return {"length": lo} if lo == hi else {"length_min": lo, "length_max": hi}
    if key == "charset":
        values = value if isinstance(value, list) else [value]
        if any(_unknown(v) for v in values):
            if len(values) != 1:
                raise ValueError("เลือกไม่ทราบอย่างเดียว หรือเลือกประเภทอักขระที่จำได้ครับ")
            return None
        if any(v not in _CHARSETS for v in values):
            raise ValueError("เลือกประเภทอักขระจากเมนู หรือเลือกไม่ทราบครับ")
        return list(dict.fromkeys(c for v in values for c in _CHARSETS[v]))
    if key == "budget":
        if value == "ไม่จำกัดเวลา":
            return 0
        match = re.fullmatch(r"(\d+)\s*(นาที|ชั่วโมง|วินาที)?", value)
        if not match:
            raise ValueError("ระบุเวลา เช่น 30 นาที หรือเลือกจากเมนูครับ")
        seconds = int(match[1]) * {None: 60, "นาที": 60, "ชั่วโมง": 3600, "วินาที": 1}[match[2]]
        if seconds < 30:
            raise ValueError("เวลาต้องอย่างน้อย 30 วินาที; หากต้องการไม่จำกัดให้เลือกโดยชัดเจนครับ")
        return seconds
    return str(raw)  # remembered literals preserve case and punctuation


def seed(form, message):
    """Only unambiguous, explicitly supplied facts; never infer unknown fields from a short answer."""
    match = re.search(r"(?<![\d-])(\d{1,2})(?:\s*[-–]\s*(\d{1,2}))?\s*(?:ตัว|หลัก|อักขระ)", message)
    if match:
        lo, hi = int(match[1]), int(match[2] or match[1])
        if 8 <= lo <= hi <= 63:
            value = {"length": lo} if lo == hi else {"length_min": lo, "length_max": hi}
            form["answers"].setdefault("length", {"value": value, "source": "user_text"})
    if "ตัวเลขล้วน" in message:
        form["answers"].setdefault("charset", {"value": ["digit"], "source": "user_text"})
    for key, pattern in (("prefix", r'(?:ขึ้นต้น(?:ด้วย)?|prefix)\s*[:=]?\s*["“]([^"”]+)["”]'),
                         ("suffix", r'(?:ลงท้าย(?:ด้วย)?|suffix)\s*[:=]?\s*["“]([^"”]+)["”]')):
        match = re.search(pattern, message, re.I)
        if match:
            form["answers"].setdefault(key, {"value": match[1], "source": "user_text"})


def questions(form):
    return [dict(QUESTIONS[key]) for key in FIELDS if key not in form["answers"]]


def prepare(form):
    batch = questions(form)
    form["waiting"] = [key for key in FIELDS if key not in form["answers"]]
    return batch


def receive(form, result):
    """Accept only answers to the exact pending questions; cancellation never authorizes work."""
    waiting = set(form.get("waiting") or [])
    by_text = {QUESTIONS[key]["question"]: key for key in waiting}
    errors = []
    for response in result.get("responses") or []:
        if not isinstance(response, dict):
            continue
        key = by_text.get(response.get("question"))
        status = response.get("status")
        if key is None or status not in ("answered", "skipped"):
            continue
        try:
            value = parse(key, response.get("user_response") if status == "answered" else None)
        except (ValueError, TypeError) as exc:
            errors.append(str(exc))
            continue
        form["answers"][key] = {"value": value, "source": status}
    form["waiting"] = []
    form["paused"] = result.get("outcome") != "submitted"
    form["error"] = " ".join(errors)


def complete(form):
    return not form.get("paused") and all(key in form["answers"] for key in FIELDS)


def advice(form):
    hints = {}
    for key, answer in form["answers"].items():
        value = answer["value"]
        if value is None or key == "budget":
            continue
        if key == "length":
            hints.update(value)
        else:
            hints[key] = value
    budget = form["answers"].get("budget", {}).get("value")
    return {"hints": hints, "max_runtime": 1800 if budget is None else budget}
