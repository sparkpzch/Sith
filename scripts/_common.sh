# Shared helpers for setup scripts. Source, don't execute.
# shellcheck shell=bash

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
MODELS_ENV="$ROOT/config/models.env"

command -v hermes >/dev/null || { echo "hermes not found in PATH" >&2; exit 1; }
[[ -f "$MODELS_ENV" ]] || { echo "missing $MODELS_ENV" >&2; exit 1; }
# shellcheck source=../config/models.env
source "$MODELS_ENV"
# API keys saved by `hflow --set-key` (0600). Exported so store_key can copy them; values
# already exported in the shell take precedence.
SECRETS_ENV="$ROOT/config/secrets.env"
if [[ -f "$SECRETS_ENV" ]]; then
  while IFS='=' read -r k v; do
    [[ "$k" =~ ^[A-Za-z_][A-Za-z0-9_]*$ && -z "${!k:-}" ]] && export "$k=$v"
  done < "$SECRETS_ENV"
fi
# Keys saved by `hermes model` live in ~/.hermes/.env; import only the vars presets name.
if [[ -f "$HERMES_HOME/.env" ]]; then
  for k in $(grep -E '^[A-Z0-9_]+_KEY_ENV=.+' "$MODELS_ENV" | cut -d= -f2 || true); do
    [[ -n "${!k:-}" ]] && continue
    v="$(grep -E "^(export )?$k=" "$HERMES_HOME/.env" | tail -1 | cut -d= -f2- || true)"
    [[ -n "$v" ]] && export "$k=$v"
  done
fi

# The persona, skills, worker SOULs and sith-guard call ~/Downloads/_Work/Sith/scripts/…: installed
# from anywhere else, every dispatch would point at a folder that does not exist.
require_home_root() {
  if [[ "$ROOT" != "$HOME/Downloads/_Work/Sith" ]]; then
    echo "✗ this folder is $ROOT, but Jedi's persona, skills and worker prompts call ~/Downloads/_Work/Sith/scripts/…" >&2
    echo "  move it to ~/Downloads/_Work/Sith, then run this script again" >&2
    exit 1
  fi
}

# preset_field PRESET FIELD  -> value of ${PRESET}_${FIELD} (empty if unset)
preset_field() { local v="${1}_${2}"; printf '%s' "${!v:-}"; }

# hermes_cmd PROFILE ARGS...  — "default" targets the root profile (no -p flag)
hermes_cmd() {
  local profile="$1"; shift
  if [[ "$profile" == "default" ]]; then hermes "$@"; else hermes -p "$profile" "$@"; fi
}

# store_key PROFILE VAR — copy $VAR from the current shell into the profile's .env (0600).
# Reads the value from the environment inside python so it never appears in argv.
store_key() {
  local profile="$1" var="$2" env_file
  [[ -n "$var" && -n "${!var:-}" ]] || return 1
  env_file="$(hermes_cmd "$profile" config env-path)"
  export "${var?}"
  ENV_FILE="$env_file" KEY_NAME="$var" python3 - <<'EOF'
import os, re, pathlib
p = pathlib.Path(os.environ["ENV_FILE"]); name = os.environ["KEY_NAME"]; val = os.environ[name]
lines = p.read_text().splitlines() if p.exists() else []
lines = [l for l in lines if not re.match(rf"^\s*(export\s+)?{re.escape(name)}=", l)] + [f"{name}={val}"]
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text("\n".join(lines) + "\n"); p.chmod(0o600)
EOF
}

# apply_preset PROFILE PRESET — point a profile's main model at a preset.
apply_preset() {
  local profile="$1" preset="$2" provider model base key_env
  provider="$(preset_field "$preset" PROVIDER)"; model="$(preset_field "$preset" MODEL)"
  base="$(preset_field "$preset" BASE_URL)";     key_env="$(preset_field "$preset" KEY_ENV)"
  # host "auto": find the server on the LAN now (flow_models.resolve_url)
  [[ "$base" == *"//auto"* ]] && base="$(python3 "$ROOT/scripts/flow_models.py" resolve-url "$base" "$model")"
  [[ -n "$provider" && -n "$model" ]] || { echo "preset '$preset' is incomplete in $MODELS_ENV" >&2; exit 1; }

  hermes_cmd "$profile" config set model.provider "$provider" >/dev/null
  hermes_cmd "$profile" config set model.default "$model" >/dev/null
  if [[ "$provider" == "custom" ]]; then
    hermes_cmd "$profile" config set model.base_url "$base" >/dev/null
  else
    hermes_cmd "$profile" config unset model.base_url >/dev/null 2>&1 || true
  fi

  # API providers read their standard env var (e.g. OPENROUTER_API_KEY) from the profile's
  # .env. A custom server needs model.api_key, set as a ${VAR} reference so the secret
  # stays in .env and never lands in config.yaml.
  local key_note="" stored=0
  [[ -n "$key_env" ]] && store_key "$profile" "$key_env" && stored=1
  if [[ "$provider" == "custom" ]]; then
    if (( stored )); then hermes_cmd "$profile" config set model.api_key "\${$key_env}" >/dev/null
    else hermes_cmd "$profile" config unset model.api_key >/dev/null 2>&1 || true; fi
  fi
  if (( stored )); then key_note=" (key: $key_env stored)"
  elif [[ "$provider" != "custom" && -n "$key_env" ]]; then
    key_note=" ⚠ export $key_env and re-run, or this profile cannot authenticate"
  fi
  echo "  ✓ $profile → [$preset] $provider:$model$key_note"
}
