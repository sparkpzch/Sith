#!/usr/bin/env python3
"""Summarize matched real-task trials. Does not invoke models or invent assessments."""
import argparse
import json
import statistics
from pathlib import Path

import sith_flow as flow

MODES = {"single-agent", "multi-agent", "multi-model"}


def summarize(trials, compare="mode"):
    if compare not in ("mode", "reasoning"):
        raise ValueError("unsupported comparison")
    if not trials:
        raise ValueError("no trials supplied")
    task_modes = {}
    rows = []
    contracts = {}
    for trial in trials:
        directory = Path(trial["run_dir"]).resolve()
        plan = flow.read(directory / "plan.json")
        state = flow.read(directory / "state.json")
        evidence = state.get("evidence")
        if not evidence or evidence["plan_hash"] != flow.digest(plan):
            raise ValueError("trial has no evidence for this plan")
        if evidence["artifacts"] != flow.artifact_hashes(directory):
            raise ValueError("trial artifacts changed after verification")
        task = trial["task"]
        mode = plan["mode"]
        policy = plan.get("reasoning", {})
        reasoning = "auto" if policy.get("auto") else "fixed"
        category = mode if compare == "mode" else reasoning
        task_modes.setdefault(task, set()).add(category)
        if compare == "reasoning":
            contract = {k: plan[k] for k in ("goal", "success", "constraints", "playbook", "mode", "budget", "verification")}
            contract["units"] = [{k: v for k, v in u.items() if k not in
                                  ("reasoning_effort", "configured_reasoning", "reasoning_decision", "model")} |
                                 {"model": {k: v for k, v in u["model"].items() if k != "reasoning"}}
                                 for u in plan["units"]]
            signature = flow.digest(contract)
            if contracts.setdefault(task, signature) != signature:
                raise ValueError("reasoning comparisons require the same task, models, checks and budgets")
        # Assessments must come from an external rubric/reviewer, never the gate alone.
        review = trial.get("assessment", {})
        for key in ("success", "false_pass"):
            if key in review and not isinstance(review[key], bool):
                raise ValueError("success/false_pass must be explicit booleans")
        coverage = review.get("evidence_coverage")
        if coverage is not None and (not isinstance(coverage, (int, float)) or not 0 <= coverage <= 1):
            raise ValueError("evidence coverage must be between zero and one")
        rows.append({"task": task, "mode": mode, "run_dir": str(directory), "verdict": state["status"],
                     "reasoning": reasoning, "policy": policy, "repairs": state.get("repairs", 0),
                     "unit_reasoning": {uid: u.get("reasoning") for uid, u in state["units"].items()},
                     "seconds": state["elapsed"], "tokens": evidence["usage"].get("tokens"),
                     "cost": evidence["usage"].get("cost"), "assessment": review})
    categories = MODES if compare == "mode" else {"auto", "fixed"}
    if any(modes != categories for modes in task_modes.values()):
        raise ValueError("each task must have trials in all three modes" if compare == "mode" else
                         "each task must have both fixed and auto reasoning trials")

    def mean_known(values):
        known = [v for v in values if v is not None]
        return {"mean": statistics.mean(known) if known else None, "known": len(known), "total": len(values)}

    return {"kind": "real-task-evaluation", "tasks": sorted(task_modes), "trials": rows,
            "modes" if compare == "mode" else "reasoning": {mode: {"trials": len(group),
                              **{key: mean_known([r["assessment"].get(key) for r in group])
                                 for key in ("success", "false_pass", "evidence_coverage", "human_interventions")},
                              **{key: mean_known([r[key] for r in group]) for key in ("seconds", "tokens", "cost", "repairs")}}
                      for mode in sorted(categories) for group in [[r for r in rows if r[compare] == mode]]},
            "limitations": ["Unknown usage/prices remain null.", "Assessments are supplied external reviews, not model consensus.",
                            "Small samples do not establish a preferred default team."]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trials", type=Path, help="JSON array: task, run_dir, external assessment")
    parser.add_argument("--compare", choices=("mode", "reasoning"), default="mode")
    args = parser.parse_args()
    print(json.dumps(summarize(flow.read(args.trials), args.compare), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
