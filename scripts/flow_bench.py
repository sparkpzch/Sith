"""Throughput benchmark for model presets (local server or OpenAI-compatible API).

    hflow --bench                    # every usable preset
    hflow --bench LOCAL OPENROUTER   # selected presets
    hflow --bench JEDI --bench-runs 3

Two tests per preset, median of N runs:
  short  ~60-token prompt, 256 output tokens  -> generation speed and latency
  long   ~4k-token prompt, 64 output tokens   -> prompt processing (prefill) speed

Metrics (streamed, measured on this machine):
  TTFT     time to first token (network + queue + prefill)
  gen t/s  output tokens / (end - first token)
  pp t/s   prompt tokens / TTFT for API endpoints (a lower bound: includes network);
           llama.cpp servers report their own exact prefill/decode speeds, which are used instead.
Results are also saved to bench/<timestamp>.json for comparison over time.
"""
from __future__ import annotations

import json
import os
import re
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime

import flow_models as fm

TESTS = {
    "short": ("Write a 180-word story about a robot secretary named Jedi.", 256),
    "long": (" ".join(f"Record {i}: sensor reading {i * 7 % 97} at station {i % 13}, status nominal."
                      for i in range(330)) + "\n\nSummarize the records above in one sentence.", 64),
}


def credentials(name: str, info: dict[str, str]) -> str | None:
    if name == fm.JEDI:
        ref = re.fullmatch(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}", info.get("api_key", ""))
        if ref:
            return os.environ.get(ref.group(1)) or fm.read_env_file(fm.HERMES_HOME / ".env").get(ref.group(1))
        return info.get("api_key") or None
    return os.environ.get(info["key_env"]) if info["key_env"] else None


def usable(name: str, info: dict[str, str]) -> tuple[bool, str]:
    if not info.get("base_url"):
        return False, f"{info['provider']} has no OpenAI-compatible base_url (OAuth/native provider)"
    if not fm.is_local_url(info["base_url"]) and not credentials(name, info):
        return False, "no API key"
    if fm.is_local_url(info["base_url"]) and not fm.reachable(info["base_url"]):
        return False, f"{info['base_url']} not reachable"
    return True, ""


def one_request(info: dict[str, str], key: str | None, prompt: str, max_tokens: int) -> dict:
    body = {"model": info["model"], "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "temperature": 0.7, "stream": True,
            "stream_options": {"include_usage": True}}
    if fm.is_local_url(info["base_url"]):  # llama.cpp-only fields
        body.update({"chat_template_kwargs": {"enable_thinking": False}, "cache_prompt": False})
    req = urllib.request.Request(
        info["base_url"].rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "hermes-flow/1.0", **({"Authorization": f"Bearer {key}"} if key else {})})

    t0 = time.perf_counter()
    t_first = t_last = None
    chunks, usage, timings = 0, {}, {}
    with urllib.request.urlopen(req, timeout=300) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:") or line == "data: [DONE]":
                continue
            data = json.loads(line[5:])
            usage = data.get("usage") or usage
            timings = data.get("timings") or timings
            for choice in data.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning"):
                    t_last = time.perf_counter()
                    t_first = t_first or t_last
                    chunks += 1
    t_end = time.perf_counter()
    if t_first is None:
        raise RuntimeError("no tokens streamed")

    out_tokens = usage.get("completion_tokens") or chunks
    in_tokens = usage.get("prompt_tokens") or timings.get("prompt_n") or 0
    ttft = t_first - t0
    gen = timings.get("predicted_per_second") or (
        (out_tokens - 1) / (t_last - t_first) if t_last and t_last > t_first and out_tokens > 1 else 0.0)
    pp = timings.get("prompt_per_second") or (in_tokens / ttft if in_tokens and ttft > 0 else 0.0)
    return {"ttft": ttft, "gen_tps": gen, "pp_tps": pp, "in": in_tokens, "out": out_tokens,
            "total": t_end - t0, "server_timings": bool(timings)}


def run(names: list[str], runs: int = 2) -> int:
    fm.load_secrets_into_environ()
    cfg = fm.read_env_file(fm.MODELS_ENV)
    names = [n.upper() for n in names] or fm.presets(cfg)
    results = []
    print(f"{'preset':<11} {'model':<34} {'test':<6} {'TTFT':>7} {'gen t/s':>8} {'pp t/s':>9} "
          f"{'in/out tok':>11} {'total':>7}")
    for name in names:
        info = fm.preset_info(cfg, name)
        ok, why = usable(name, info)
        if not ok:
            print(f"{name:<11} {info['model'][:34]:<34} skipped: {why}")
            continue
        key = credentials(name, info)
        for test, (prompt, max_tokens) in TESTS.items():
            samples, error = [], ""
            for _ in range(runs):
                try:
                    samples.append(one_request(info, key, prompt, max_tokens))
                except (urllib.error.URLError, RuntimeError, TimeoutError, json.JSONDecodeError) as exc:
                    error = getattr(exc, "code", "") and f"HTTP {exc.code}" or str(exc)[:60]
                    break
            if not samples:
                print(f"{name:<11} {info['model'][:34]:<34} {test:<6} error: {error}")
                results.append({"preset": name, "model": info["model"], "test": test, "error": error})
                continue
            med = {k: statistics.median(s[k] for s in samples) for k in ("ttft", "gen_tps", "pp_tps", "total")}
            last = samples[-1]
            pp_note = "" if last["server_timings"] else "≥"
            tokens = f"{last['in']}/{last['out']}"
            print(f"{name:<11} {info['model'][:34]:<34} {test:<6} {med['ttft']:>6.2f}s {med['gen_tps']:>8.1f} "
                  f"{pp_note + format(med['pp_tps'], '.0f'):>9} {tokens:>11} {med['total']:>6.1f}s")
            results.append({"preset": name, "model": info["model"], "provider": info["provider"],
                            "local": fm.is_local_url(info["base_url"]), "test": test, "runs": len(samples),
                            **{k: round(v, 3) for k, v in med.items()}, "in_tokens": last["in"],
                            "out_tokens": last["out"]})

    out_dir = fm.ROOT / "bench"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"\n≥ = client-side estimate incl. network (API); exact server numbers otherwise.  saved: {path}")
    return 0
