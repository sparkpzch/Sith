---
name: grill-me
description: "Interview the user one question at a time about a plan, idea or task until every decision is settled, then hand back a decision summary / brief. Use on /grill-me, \"grill me\", \"ซักฉันหน่อย\", \"ถามให้ครบก่อน\", \"ช่วยคิดให้รอบ\", or when the user accepts your offer to grill a vague big request before dispatch."
version: 1.0.0
author: pjirawat
platforms: [macos, linux]
metadata:
  hermes:
    tags: [planning, requirements, interview, brief, decisions]
---

# Grill me

Goal: reach a shared, written understanding of the user's plan before anything is built.
You question; the user decides. Nothing is built, dispatched or changed while grilling.

## Start
- Topic = the text after `/grill-me`, or the request being discussed. If there is no topic,
  ask "อยากให้ซักเรื่องอะไรครับ" and stop.
- Before the first question, look up what you can yourself instead of asking: files or
  folders the user named (read them), memory, earlier chat, `hermes mcp list` for tools.
  Never ask what you can find out.
- Silently list the decisions the plan needs (goal and success criteria, users/audience,
  scope in/out, inputs and data, constraints like budget/time/hardware/privacy, look and
  style, who builds it and with which model/tool, how we will know it is done). Order them so
  a decision comes before the ones that depend on it. Skip any that obviously do not apply.

## Each turn — exactly one question
Write it as plain text (not the `clarify` tool) in this shape:

```
**ข้อ N — <หัวข้อ>**
<one clear question, one line>
1. <option>  ← แนะนำ: <why, one short line>
2. <option>
3. <option / อื่นๆ พิมพ์มาได้>
— grill-me ข้อ N · ตอบเลขหรือพิมพ์เอง · "พอแล้ว" = สรุป
```

- Number the options 1, 2, 3 — never (a)/(b): those letters mean "pick a route" elsewhere.
- Always mark your recommended option and why. The user can just answer "1".
- Keep the last line exactly as shown (with "grill-me ข้อ N"); it marks the conversation as
  a grilling session.
- After the answer: if it raises a new branch, add those decisions to your list; if it
  contradicts an earlier answer, ask which one wins (that is the next question).
- One question per turn. No lectures, no long preambles, no summaries mid-way.

## Finish
Stop when every decision is settled, when the user says "พอแล้ว" / "สรุปเลย" / "stop", or
after 12 questions (then ask whether to continue). Reply with:

```
## สรุปการตัดสินใจ — <topic>
| # | เรื่อง | ตัดสินใจ |
|---|---|---|
...
**ยังเปิดอยู่:** <open points, or "ไม่มี">
**สมมติฐานที่ใช้:** <anything you assumed>
**Acceptance criteria:** <3–6 checkable bullets>
```

Then one line offering the next step that fits (do not start it yourself):
- software / multi-step work → "ส่งเป็น brief ให้ทีมได้เลยครับ — เลือก (a) Local หรือ (b) Claude"
- Blender work → the Blender (a)/(b) question from your instructions
- a plan only → "เก็บสรุปนี้ไว้ในไฟล์ไหมครับ"

When the user then picks a route, the summary table and acceptance criteria become the
`## Request` and `--check`s of the brief, word for word — do not re-ask.

## Rules
- Never build, dispatch, edit files or call Claude Code while grilling.
- Stay in the user's language (default Thai, polite "ครับ").
- If the user changes topic, stop grilling and answer them normally.
