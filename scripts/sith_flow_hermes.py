#!/usr/bin/env python3
"""Private subprocess adapter; stdout contains only explicitly allowlisted public data.

Run with Hermes' Python, not the system Python. Credentials stay in this process.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def endpoint(value):
    parts = urlsplit(value or "")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("credential-bearing endpoint is not supported")
    return urlunsplit(parts)


def snapshot():
    from hermes_cli.config import load_config_readonly, get_compatible_custom_providers
    from hermes_cli.models import list_available_providers
    config = load_config_readonly()
    model = config.get("model", {})
    if isinstance(model, str):
        model = {"default": model}
    current = {"provider": model.get("provider", ""), "model": model.get("default", ""),
               "base_url": endpoint(model.get("base_url", "")),
               "reasoning": config.get("agent", {}).get("reasoning_effort")}
    custom = get_compatible_custom_providers(config)
    custom_ids = {str(p.get("name") or p.get("id")) for p in custom}
    configured = {current["provider"]} | custom_ids | set(config.get("providers", {}))
    providers = {p["id"]: {"id": p["id"], "credential_present": bool(p.get("authenticated"))}
                 for p in list_available_providers()}
    for pid in configured:
        providers.setdefault(pid, {"id": pid, "credential_present": None})
    for p in providers.values():
        p.update(configured=p["id"] in configured or p["credential_present"] is True,
                 catalog_reachable=None, inference_verified=False, checked_at=time.time(),
                 reason="credential presence does not prove inference entitlement")
        if p["id"] in custom_ids or p["id"] == "custom":
            # Hermes' picker treats a custom URL alone as authenticated; that is
            # insufficient evidence for our credential-present field.
            try:
                resolved = resolve(p["id"])
                key = resolved.get("api_key")
                p["credential_present"] = bool(key and key not in ("no-key", "EMPTY", "not-needed", "dummy"))
            except Exception:
                p["credential_present"] = None
    home = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
    auth_fingerprints = {name: hashlib.sha256((home / name).read_bytes()).hexdigest()
                         for name in ("auth.json", ".env") if (home / name).exists()}
    cfg_hash = fingerprint(config)
    return {"current": current, "providers": list(providers.values()),
            "config_fingerprint": cfg_hash,
            "fingerprint": fingerprint([cfg_hash, auth_fingerprints])}


def resolve(provider, model=None):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    return resolve_runtime_provider(requested=provider, target_model=model)


def catalog(payload):
    provider = payload["provider"]
    from hermes_cli.models import provider_model_ids
    runtime = resolve(provider)
    url = endpoint(runtime.get("base_url", ""))
    rows, reached, reason = [], None, "catalog source does not prove inference entitlement"
    # Only probe the resolved endpoint, never a guessed vendor endpoint or token URL.
    if url and runtime.get("api_mode") in ("chat_completions", "responses", "openai", None):
        headers = {"Accept": "application/json"}
        if runtime.get("api_key"):
            headers["Authorization"] = "Bearer " + runtime["api_key"]
        try:
            with urllib.request.urlopen(urllib.request.Request(url.rstrip("/") + "/models", headers=headers), timeout=5) as response:
                data = json.load(response)
            rows = data.get("data", [])
            reached = True
        except urllib.error.HTTPError as exc:
            reached, reason = False, f"catalog HTTP {exc.code}; inference not verified"
        except Exception:
            reached, reason = False, "catalog unavailable; inference not verified"
    if not rows:
        rows = [{"id": x} for x in provider_model_ids(provider)]
    models = []
    seen = set()
    for row in rows:
        mid = row.get("id") if isinstance(row, dict) else str(row)
        if not mid or mid in seen:
            continue
        seen.add(mid)
        # Only use explicit metadata; model names, vendor and price are not evidence.
        caps = row.get("capabilities", {}) if isinstance(row, dict) else {}
        caps = {k: v for k, v in caps.items() if isinstance(v, bool)} if isinstance(caps, dict) else {}
        models.append({"model": mid, "base_url": url, "capabilities": caps,
                       **({"reasoning_efforts": row["reasoning_efforts"]} if isinstance(row, dict) and "reasoning_efforts" in row else {}),
                       "kind": row.get("type", "unknown"),
                       "source": "resolved-endpoint" if reached else "Hermes catalog (readiness unknown)",
                       "pricing": None, "underlying_identity": None})
    return {"models": models, "catalog_reachable": reached, "reason": reason, "inference_verified": False}


def make_agent(payload):
    from run_agent import AIAgent
    selected = payload["model"]
    runtime = resolve(selected["provider"], selected["model"])
    if selected.get("base_url") and endpoint(runtime.get("base_url", "")) != selected["base_url"]:
        raise ValueError("resolved endpoint changed")
    kwargs = {k: runtime[k] for k in ("provider", "api_mode", "base_url", "api_key", "acp_command", "acp_args") if runtime.get(k)}
    agent = AIAgent(**kwargs, requested_provider=selected["provider"], model=selected["model"],
                    max_iterations=1, enabled_toolsets=[], fallback_model={}, credential_pool=None,
                    quiet_mode=True, save_trajectories=False, skip_context_files=True,
                    skip_memory=True, skip_background_review=True, load_soul_identity=False,
                    run_budget_seconds=payload["seconds"], side_agent=True,
                    reasoning_config={"effort": selected["reasoning"]} if selected.get("reasoning") else None)
    # Pin a tool-free surface even on Hermes versions where [] means default tools.
    agent.tools = []
    agent.valid_tool_names = set()
    return agent, runtime


def preflight(payload):
    agent, runtime = make_agent(payload)
    return {"initialized": True, "tools": len(agent.tools),
            "fallbacks": len(getattr(agent, "_fallback_chain", [])),
            "model": payload["model"]["model"], "inference_called": False}


def execute(payload):
    agent, runtime = make_agent(payload)
    result = agent.run_conversation(payload["prompt"], conversation_history=[])
    if result.get("error") or result.get("partial") or result.get("completed") is False:
        raise ValueError("inference incomplete")
    answer = result.get("final_response")
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("empty inference result")
    # Never surface the resolved key even if a backend echoed its own credential.
    secret = runtime.get("api_key")
    if secret and len(secret) > 5:
        answer = answer.replace(secret, "[REDACTED]")
    return answer


def main():
    sys.path.insert(0, sys.argv[1])
    import hermes_bootstrap  # noqa: F401
    action = sys.argv[2]
    payload = json.load(sys.stdin)
    try:
        # Keep third-party startup/auth chatter off the public output channel.
        with contextlib.redirect_stdout(sys.stderr):
            if action in ("execute", "preflight"):
                # Parent workflow hooks would try to route a synthesis unit back
                # into another team. Keep this fresh tool-free child independent.
                from hermes_cli.plugins_discovery import suppress_plugin_discovery
                with suppress_plugin_discovery():
                    result = execute(payload) if action == "execute" else preflight(payload)
            else:
                result = {"snapshot": snapshot, "catalog": lambda: catalog(payload)}[action]()
        sys.stdout.write(result if action == "execute" else json.dumps(result))
        return 0
    except Exception:
        # No raw exception, token, endpoint request or provider response in reports.
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
