#!/usr/bin/env bash
# Create / update the Hermes Flow worker profiles from config/models.env.
# Idempotent: re-run after editing models.env or any profiles/*/SOUL.md.
#
#   ./scripts/setup-profiles.sh                 # full setup
#   ./scripts/setup-profiles.sh --models-only   # only re-point models (used by `hflow --mode/--set`)
set -euo pipefail
source "$(dirname "$0")/_common.sh"
MODELS_ONLY=0; [[ "${1:-}" == "--models-only" ]] && MODELS_ONLY=1
(( MODELS_ONLY )) || require_home_root

# profile | role var | bundled skills? | toolsets to keep (everything else is disabled) | description
# Fewer toolsets = smaller prompt on every call: ~17k tokens with all tools vs ~4-10k (measured).
PROFILES=(
  "flow-expander|ROLE_EXPANDER|no|terminal file|Turns a raw user request into a testable YAML spec (goal, scope, assumptions, acceptance criteria). Does not do the task."
  "flow-executor|ROLE_EXECUTOR|yes|terminal file code_execution web todo skills|Executes a spec end to end with tools, self-checks every acceptance criterion, then hands off for review."
  "flow-verifier|ROLE_VERIFIER|yes|terminal file code_execution skills|Independent reviewer: verifies each acceptance criterion with evidence and decides PASS or request changes."
  "flow-summarizer|ROLE_SUMMARIZER|no|file|Writes the final user-facing REPORT.md from the spec, work notes and review verdict."
  "flow-coder|CODE_LOCAL|yes|terminal file todo web skills|Single coding agent run by code_run.py (Jedi's coding harness) on any models.env preset: explore, plan, edit, test, report."
)

# set_toolsets PROFILE "keep list" — enable exactly these built-in toolsets on the cli platform
set_toolsets() {
  local profile="$1" keep=" $2 " name state to_disable=()
  while read -r state name; do
    [[ "$state" == "enabled" && "$keep" != *" $name "* ]] && to_disable+=("$name")
  done < <(hermes -p "$profile" tools list 2>/dev/null \
            | awk '/^Built-in toolsets/{b=1;next} /^[^ ]/{b=0} b && ($2=="enabled"||$2=="disabled"){print $2, $3}')
  if (( ${#to_disable[@]} )); then hermes -p "$profile" tools disable "${to_disable[@]}" >/dev/null; fi
  # shellcheck disable=SC2086  # intentional word splitting of the keep list
  hermes -p "$profile" tools enable $2 >/dev/null
  echo "    tools: $2"
}

# limit_parallel PROFILE — cap side requests (subagents, auxiliary tasks) at API_MAX_PARALLEL.
# Defaults are 10 parallel subagents and unlimited auxiliary calls, which bursts past the
# provider's concurrency quota (HTTP 429 concurrency_limit) on a shared key.
AUX_TASKS=(title_generation compression session_search approval)
limit_parallel() {
  local profile="$1" n="${API_MAX_PARALLEL:-1}" task
  hermes_cmd "$profile" config set delegation.max_concurrent_children "$n" >/dev/null
  for task in "${AUX_TASKS[@]}"; do
    hermes_cmd "$profile" config set "auxiliary.$task.max_concurrency" "$n" >/dev/null
  done
  hermes_cmd "$profile" config set agent.local_stream_stale_timeout "${LOCAL_STREAM_STALE_TIMEOUT:-240}" >/dev/null
}

existing="$(hermes profile list 2>/dev/null || true)"
for entry in "${PROFILES[@]}"; do
  IFS='|' read -r name role_var skills keep desc <<<"$entry"
  preset="${!role_var}"
  # flow-coder: code_run.py points it at the chosen preset before every run; start on CODE_LOCAL's
  if [[ "$name" == flow-coder ]]; then
    [[ "$preset" == hermes:* ]] && preset="${preset#hermes:}" || preset="LOCAL"
    (( MODELS_ONLY )) && continue
  fi
  if (( MODELS_ONLY )); then
    [[ "$preset" == JEDI ]] || apply_preset "$name" "$preset"   # JEDI roles: applied by hflow
    continue
  fi
  if grep -qw -- "$name" <<<"$existing"; then
    echo "• $name (update)"
  else
    flags=(--description "$desc")
    [[ "$skills" == "no" ]] && flags+=(--no-skills)
    hermes profile create "$name" "${flags[@]}" >/dev/null
    echo "• $name (created)"
  fi
  install -m 0644 "$ROOT/profiles/$name/SOUL.md" "$HERMES_HOME/profiles/$name/SOUL.md"
  if [[ "$preset" == JEDI ]]; then echo "  ↷ $name follows Jedi (synced below)"; else apply_preset "$name" "$preset"; fi
  set_toolsets "$name" "$keep"
  limit_parallel "$name"
  if [[ "$name" == flow-coder ]]; then
    # Hermes' own coding posture (workspace snapshot, verify commands) + a nudge to verify before stopping
    hermes -p flow-coder config set agent.coding_context on >/dev/null
    hermes -p flow-coder config set agent.verify_on_stop true >/dev/null
    hermes -p flow-coder config set agent.api_max_retries 1 >/dev/null   # a dead server → PROVIDER_ERROR fast
    rm -f "$ROOT/runs/claude/coder-preset.json"   # code_run re-points it on the next run
    echo "    coding posture on, verify-on-stop on"
  fi
done
limit_parallel default   # Jedi shares the same key, so its side requests count too
echo "✓ parallel side requests per profile: ${API_MAX_PARALLEL:-1} (subagents + auxiliary) · local stream stall cutoff: ${LOCAL_STREAM_STALE_TIMEOUT:-240}s"
(( MODELS_ONLY )) && exit 0
python3 "$ROOT/scripts/hflow.py" --sync   # roles set to JEDI copy Jedi's model + credentials

# Dispatcher (runs in the default profile's gateway):
#  - max_in_progress 1: a single local GPU slot; parallel workers would just queue and time out.
#    Raise it when every role uses an API preset.
#  - dispatch_interval 10s instead of 60s: each stage hand-off waited up to a minute.
cfg="$HERMES_HOME/config.yaml"
cp "$cfg" "$cfg.bak-hflow-$(date +%Y%m%d%H%M%S)"
hermes config set kanban.max_in_progress 1 >/dev/null
hermes config set kanban.dispatch_interval_seconds 10 >/dev/null
echo "✓ kanban: max_in_progress=1, dispatch_interval_seconds=10"
echo
echo "Done. Apply to the running dispatcher:  hermes gateway restart"
