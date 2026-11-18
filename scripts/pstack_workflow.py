"""Hermes adaptation of PStack's task-specific engineering workflows.

This module selects instructions only; code_run owns engines, checks and retries.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REFERENCES = ROOT / "skills" / "pstack" / "references"
PLAYBOOKS = {
    "bug-fix": "Reproduce the defect, identify its cause, fix and repeat the original journey.",
    "feature": "Understand the subsystem, choose the data shape, implement and exercise the feature.",
    "refactor": "Pin the behavior contract, subtract dead structure, reshape and prove equivalence.",
    "performance": "Measure a baseline, test a bottleneck hypothesis and compare equivalent runs.",
}


def instructions(playbook: str, planning: bool = False) -> str:
    if playbook not in PLAYBOOKS:
        raise ValueError(f"unknown PStack playbook: {playbook}")
    procedure = (REFERENCES / f"{playbook}.md").read_text(encoding="utf-8")
    verification = (REFERENCES / "verification.md").read_text(encoding="utf-8")
    mode = ("Planning only: inspect and propose repro, implementation and verification steps. "
            "Do not edit files or start app instances." if planning else
            "Execute within the working agreement. The harness alone owns retry limits and verdicts.")
    return f"\n\n## PStack for Hermes: {playbook}\n{mode}\n\n{procedure}\n\n{verification}\n"


def runtime_evidence(commands: list[str], results: list[dict]) -> dict:
    """Only harness-executed checks count, never the engine's completion text."""
    matched = [r for r in results if r["check"] in commands]
    status = ("fail" if any(r["result"] != "pass" for r in matched) else
              "pass" if commands and len(matched) == len(commands) else "unverified")
    return {"status": status, "checks": matched,
            "scope": "operator-designated runtime checks; inspect commands for behavior coverage"}
