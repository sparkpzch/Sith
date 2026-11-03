"""Deterministic, model-neutral reasoning policy. No inference or global config writes."""
from __future__ import annotations

LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
SIGNALS = ("complexity", "uncertainty", "impact")


def settings(value):
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - {"auto", "effort", "max_effort", *SIGNALS}:
        raise ValueError("invalid reasoning settings")
    result = {"auto": False, "max_effort": "high", **value}
    if not isinstance(result["auto"], bool):
        raise ValueError("reasoning.auto must be a boolean")
    for key in ("effort", "max_effort"):
        if key in result and result[key] not in LEVELS:
            raise ValueError(f"invalid reasoning {key}")
    for key in SIGNALS:
        if key in result and result[key] not in ("low", "medium", "high", "unknown"):
            raise ValueError(f"invalid reasoning {key}")
    return result


def supported(model):
    values = model.get("reasoning_efforts")
    if values is None:
        return None
    if not isinstance(values, list) or any(v not in LEVELS for v in values):
        raise ValueError("invalid model reasoning_efforts metadata")
    return [v for v in LEVELS if v in values]


def declarations(value):
    if not isinstance(value, dict) or set(value) != {"models"} or not isinstance(value["models"], list):
        raise ValueError("reasoning-models.json must contain a models array")
    seen = set()
    for row in value["models"]:
        if (not isinstance(row, dict) or set(row) != {"provider", "model", "reasoning_efforts"}
                or not all(isinstance(row.get(k), str) and row[k].strip() for k in ("provider", "model"))):
            raise ValueError("reasoning declaration requires exact provider, model and reasoning_efforts")
        key = (row["provider"], row["model"])
        if key in seen or supported(row) is None:
            raise ValueError("duplicate or unknown reasoning declaration")
        seen.add(key)
    return value["models"]


def choose(model, policy, override=None):
    policy = settings(policy)
    support = supported(model)
    requested = override if override is not None else policy.get("effort")
    source, reason = "default", "Auto is off; preserving the configured effort."
    actual = model.get("reasoning")
    if requested is not None:
        if requested not in LEVELS:
            raise ValueError("invalid reasoning effort override")
        if support is None or requested not in support:
            raise ValueError("requested reasoning effort is unsupported or unknown; configure exact provider/model reasoning_efforts")
        source, actual, reason = "manual", requested, "Explicit task/unit selection takes precedence over Auto."
    elif policy["auto"]:
        signals = {k: policy.get(k, "unknown") for k in SIGNALS}
        known = [v for v in signals.values() if v != "unknown"]
        # An explicitly high signal is sufficient. Otherwise require all signals to
        # avoid treating missing information as evidence that the task is easy.
        requested = "high" if "high" in known else (
            max(known, key=("low", "medium", "high").index) if len(known) == len(SIGNALS) else None)
        if requested is None:
            reason = "Assessment incomplete; preserving the configured effort."
        elif not support:
            reason = "Model effort support is unknown or unavailable; preserving the configured effort."
        else:
            ceiling = LEVELS.index(policy["max_effort"])
            candidates = [v for v in support if LEVELS.index(v) <= ceiling]
            if candidates:
                # Prefer the closest supported level within the approved ceiling.
                actual = min(candidates, key=lambda v: (abs(LEVELS.index(v) - LEVELS.index(requested)), LEVELS.index(v)))
                source = "auto"
                reason = "; ".join(f"{k}={v}" for k, v in signals.items())
            else:
                reason = "No supported effort within the Auto ceiling; preserving the configured effort."
    decision = {"source": source, "requested": requested, "effective": actual,
                "support": "unknown" if support is None else "declared", "reason": reason,
                "repair_effort": None}
    # One preapproved step on checks explicitly marked reasoning-related, never
    # on transport errors. The existing time and repair budgets still apply.
    if source == "auto":
        higher = [v for v in support if LEVELS.index(actual) < LEVELS.index(v) <= LEVELS.index(policy["max_effort"])]
        decision["repair_effort"] = higher[0] if higher else None
    return decision
