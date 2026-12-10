#!/usr/bin/env bash
# Turn the default Hermes profile into "Sith", an intelligent personal secretary.
# Backs up the current SOUL.md / config.yaml first. Idempotent.
#
#   ./scripts/setup-sith.sh               # persona + skin + hermes-flow skill + model from ROLE_JEDI
#   ./scripts/setup-sith.sh --keep-model  # everything except the model
#   ./scripts/setup-sith.sh --model-only  # only re-point the model (used by `hflow --mode/--set`)
set -euo pipefail
source "$(dirname "$0")/_common.sh"
MODE="${1:-}"

# ROLE_JEDI=JEDI would be circular: Sith then simply keeps its `hermes model` choice.
set_jedi_model() { [[ "$ROLE_JEDI" == JEDI ]] && { echo "  ↷ Sith keeps its own model (hermes model)"; return; }; apply_preset default "$ROLE_JEDI"; }

if [[ "$MODE" == "--model-only" ]]; then
  set_jedi_model
  exit 0     # flow_models.apply re-syncs the fallback chain itself
fi
require_home_root

# Global hflow command keeps the caller's working directory and uses this installation.
mkdir -p "$HOME/.local/bin"
printf '#!/bin/sh\nexec python3 "%s/scripts/hflow.py" "$@"\n' "$ROOT" > "$HOME/.local/bin/hflow"
chmod 755 "$HOME/.local/bin/hflow"
printf '#!/bin/sh\nexec python3 "%s/scripts/sith_flow.py" "$@"\n' "$ROOT" > "$HOME/.local/bin/sith-flow"
chmod 755 "$HOME/.local/bin/sith-flow"

stamp="$(date +%Y%m%d%H%M%S)"
[[ -f "$HERMES_HOME/SOUL.md" ]] && cp "$HERMES_HOME/SOUL.md" "$HERMES_HOME/SOUL.md.bak-sith-$stamp"
cp "$HERMES_HOME/config.yaml" "$HERMES_HOME/config.yaml.bak-sith-$stamp"

# Symlink (not copy) so edits in this repo are live on the next session — no setup re-run.
ln -sfn "$ROOT/profiles/sith/SOUL.md" "$HERMES_HOME/SOUL.md"
mkdir -p "$HERMES_HOME/skins"
ln -sfn "$ROOT/profiles/sith/skin.yaml" "$HERMES_HOME/skins/sith.yaml"
hermes config set display.skin sith >/dev/null
# Retired 3D integration must stay absent on reinstall.
hermes config unset mcp_servers.blender >/dev/null 2>&1 || true
hermes config unset mcp_servers.blender-mcp >/dev/null 2>&1 || true
# Load the complete workflow persona (the implicit no-window cap is only 20,000 chars).
context_cap="$(hermes config get context_file_max_chars 2>/dev/null || true)"
if [[ ! "$context_cap" =~ ^[0-9]+$ ]] || (( context_cap < 32000 )); then
  hermes config set context_file_max_chars 32000 >/dev/null
fi
echo "✓ Sith persona + skin installed (backups: *.bak-sith-$stamp)"

# Software work goes through hflow (team + evidence gate) or claude_run.py. delegate_task
# would skip both, and a prompt rule alone did not stop a small model from using it.
hermes tools disable delegation >/dev/null
echo "✓ delegate_task disabled for Sith (software work: code_run.py or hflow)"

# Code-level guard rails (no claimed-but-not-run dispatch, no clarify loops). Copied, not
# linked: Hermes plugins run in-process, so the installed copy changes only through here.
mkdir -p "$HERMES_HOME/plugins/sith-guard"
install -m 0644 "$ROOT/plugins/sith-guard/plugin.yaml" "$ROOT/plugins/sith-guard/__init__.py" "$ROOT/plugins/sith-guard/wifi_interview.py" "$ROOT/plugins/sith-guard/flow_ui.py" \
  "$HERMES_HOME/plugins/sith-guard/"
hermes plugins disable jedi-guard >/dev/null 2>&1 || true
hermes plugins enable sith-guard >/dev/null
hermes tools enable sith_flow >/dev/null
echo "✓ sith-guard plugin installed + enabled"

# Aunda — authorized pentest in a Kali-based Docker container (per-command approval on the
# Mac) + its workflow plugin. Config comes from config/aunda.env; with no AUNDA_CONTAINER
# the tool installs disabled.
for ap in aunda aunda-workflow aunda-parallels; do
  # symlink the dir so repo edits (code + plugin.yaml) are live on the next session
  rm -rf "$HERMES_HOME/plugins/$ap"
  ln -sfn "$ROOT/plugins/$ap" "$HERMES_HOME/plugins/$ap"
done
AUNDA_ENV="$ROOT/config/aunda.env"
AUNDA_ARTIFACTS=""; AUNDA_SCOPE=""; AUNDA_AUTOAPPROVE_TTL=""
AUNDA_PARALLELS_VM=""; AUNDA_PARALLELS_SSH=""; AUNDA_PARALLELS_SSH_KEY=""; AUNDA_WIFI_IFACE=""
AUNDA_MITM_IFACE=""; AUNDA_MITM_PSK_FILE=""
AUNDA_RADIUS_IFACE=""; AUNDA_RADIUS_EAP_USER_FILE=""
# shellcheck disable=SC1090
[[ -f "$AUNDA_ENV" ]] && source "$AUNDA_ENV"
# Host-side Aunda helpers (auto-approve token, cve_lookup, external-data mode) + the workflow
# plugin — always on. Live commands run in the Parallels Kali VM (aunda-parallels, below).
hermes config set plugins.entries.aunda.settings.artifacts_dir "${AUNDA_ARTIFACTS:-}" >/dev/null
hermes config set plugins.entries.aunda.settings.autoapprove_ttl "${AUNDA_AUTOAPPROVE_TTL:-0}" >/dev/null
hermes plugins enable aunda >/dev/null
hermes plugins enable aunda-workflow >/dev/null
echo "✓ Aunda host-side helpers + workflow enabled (auto-approve · cve_lookup · external-data mode)"

# Aunda (Parallels) — VM-only backend: each command runs over SSH into a Kali VM, so the VM's
# passed-through USB WiFi radio is reachable. Replaces Docker. Enabled when AUNDA_PARALLELS_VM
# is set in config/aunda.env; same scope + per-command approval + audit as the Docker backend.
if [[ -n "$AUNDA_PARALLELS_VM" ]]; then
  hermes config set plugins.entries.aunda-parallels.settings.vm "$AUNDA_PARALLELS_VM" >/dev/null
  [[ -n "$AUNDA_PARALLELS_SSH" ]]     && hermes config set plugins.entries.aunda-parallels.settings.ssh_target "$AUNDA_PARALLELS_SSH" >/dev/null
  [[ -n "$AUNDA_PARALLELS_SSH_KEY" ]] && hermes config set plugins.entries.aunda-parallels.settings.ssh_key "$AUNDA_PARALLELS_SSH_KEY" >/dev/null
  [[ -n "$AUNDA_WIFI_IFACE" ]]        && hermes config set plugins.entries.aunda-parallels.settings.wifi_iface "$AUNDA_WIFI_IFACE" >/dev/null
  [[ -n "$AUNDA_MITM_IFACE" ]]        && hermes config set plugins.entries.aunda-parallels.settings.mitm_iface "$AUNDA_MITM_IFACE" >/dev/null
  [[ -n "$AUNDA_MITM_PSK_FILE" ]]     && hermes config set plugins.entries.aunda-parallels.settings.mitm_psk_file "$AUNDA_MITM_PSK_FILE" >/dev/null
  [[ -n "$AUNDA_RADIUS_IFACE" ]]      && hermes config set plugins.entries.aunda-parallels.settings.radius_iface "$AUNDA_RADIUS_IFACE" >/dev/null
  [[ -n "$AUNDA_RADIUS_EAP_USER_FILE" ]] && hermes config set plugins.entries.aunda-parallels.settings.radius_eap_user_file "$AUNDA_RADIUS_EAP_USER_FILE" >/dev/null
  hermes config set plugins.entries.aunda-parallels.settings.scope "${AUNDA_SCOPE:-}" >/dev/null
  hermes config set plugins.entries.aunda-parallels.settings.autoapprove_ttl "${AUNDA_AUTOAPPROVE_TTL:-0}" >/dev/null
  hermes plugins enable aunda-parallels >/dev/null
  echo "✓ Aunda (Parallels VM) enabled — VM '$AUNDA_PARALLELS_VM' via ${AUNDA_PARALLELS_SSH:-ssh}, scope='${AUNDA_SCOPE:-UNRESTRICTED}', approval on the Mac"
  echo "  in the VM: enable sshd + authorize the key; unlock approvals: scripts/aunda-autoapprove.sh on"
else
  hermes plugins disable aunda-parallels >/dev/null 2>&1 || true
fi

# Aunda (Parallels) — Build the Mac Wi-Fi scan helper (CoreWLAN) if the source exists.
# The binary is built to ~/.local/bin/wifi_scan_mac and its absolute path is recorded
# in the plugin config (wifi_mac_helper). Location Services permission for the actual
# launcher is a manual step the operator must grant; this setup only compiles and configures.
if [[ -f "$ROOT/plugins/aunda-parallels/wifi_scan_mac.swift" ]]; then
  MAC_HELPER_BIN="$HOME/.local/bin/wifi_scan_mac"
  mkdir -p "$HOME/.local/bin"
  echo "  Building wifi_scan_mac.swift..."
  if swiftc -module-cache-path /tmp/sith-wifi-swift-cache "$ROOT/plugins/aunda-parallels/wifi_scan_mac.swift" -o "$MAC_HELPER_BIN" 2>/dev/null; then
    hermes config set plugins.entries.aunda-parallels.settings.wifi_mac_helper "$MAC_HELPER_BIN" >/dev/null
    echo "✓ Mac Wi-Fi scan helper built and configured at $MAC_HELPER_BIN"
    echo "  (Remember: grant Location Services to the actual Hermes launcher in System Settings > Privacy & Security > Location Services)"
  else
    echo "✗ Failed to build wifi_scan_mac.swift (see swiftc output above). Mac Wi-Fi scan will remain unsupported."
  fi
fi

# Skills live in this repo and are loaded in place (edits apply without reinstalling).
# Folders that no longer exist (an old location of this repo) are dropped.
skills_dir="$ROOT/skills"
current="$(hermes config get skills.external_dirs 2>/dev/null || true)"
ROOT_SKILLS="$skills_dir" CURRENT="$current" python3 - <<'EOF' | xargs -0 hermes config set skills.external_dirs >/dev/null
import json, os, sys
from pathlib import Path
try:
    dirs = json.loads(os.environ["CURRENT"].replace("'", '"'))
    dirs = dirs if isinstance(dirs, list) else []
except Exception:
    dirs = []
dirs = [d for d in dirs if isinstance(d, str) and os.path.isdir(os.path.expanduser(d))
        and Path(os.path.expanduser(d)).name != "Jedi"
        and "Jedi" not in Path(os.path.expanduser(d)).parts]
if os.environ["ROOT_SKILLS"] not in dirs:
    dirs.append(os.environ["ROOT_SKILLS"])
sys.stdout.write(json.dumps(dirs))
EOF
echo "✓ skills.external_dirs → $(hermes config get skills.external_dirs)"
ROOT_SKILLS="$skills_dir" HERMES_HOME="$HERMES_HOME" python3 - <<'EOF'
import os, shutil, time
from pathlib import Path
src = Path(os.environ["ROOT_SKILLS"])
home = Path(os.environ["HERMES_HOME"])
for skill in src.iterdir():
    if not (skill / "SKILL.md").is_file():
        continue
    dest = home / "skills" / skill.name
    if dest.is_symlink() and dest.resolve() == skill.resolve():
        continue
    if dest.exists() or dest.is_symlink():
        backup = home / "backups" / ("sith-skills-" + str(time.time_ns()))
        backup.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dest), str(backup / skill.name))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(skill, target_is_directory=True)
EOF

# The bundled `obsidian` skill writes notes directly with write_file; Sith uses our
# `obsidian-vault` skill instead (vault.py propose → user approves → apply).
current="$(hermes config get skills.disabled 2>/dev/null || true)"
CURRENT="$current" python3 - <<'EOF' | xargs -0 hermes config set skills.disabled >/dev/null
import json, os, sys
raw = os.environ["CURRENT"].strip()
raw = "" if "not set" in raw else raw
try:
    names = json.loads(raw.replace("'", '"')) if raw.startswith("[") else \
        [l.strip(" -") for l in raw.splitlines() if l.strip(" -")]
except Exception:
    names = []
names = [n for n in names if n and n not in ("None", "null", "[]")]
sys.stdout.write(json.dumps(sorted(set(names) | {"obsidian", "blender-scene-build"})))
EOF
echo "✓ bundled obsidian skill off (Sith: obsidian-vault skill + approval) — vault: $("$ROOT/scripts/vault.py" where 2>&1 | head -1)"

if [[ "$MODE" != "--keep-model" ]]; then
  set_jedi_model
fi
# Sith's own model fallback (JEDI_FALLBACK in models.env → Hermes fallback_model)
python3 -c "import sys; sys.path.insert(0, '$ROOT/scripts'); import flow_models; flow_models.sync_jedi_fallback()"
echo "Start a new session to load the changes:  hermes   (messaging: hermes gateway restart)"
