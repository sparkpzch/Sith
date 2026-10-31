#!/usr/bin/env bash
# Set the Aunda external-data mode — how much outside information the pentest may use.
# Default (no file) is FULL. Change it ONLY when you want to, e.g. for a clean benchmark.
#
#   full   web toolset ON  + CVE DBs ON    (normal work; default)
#   cve    web toolset OFF + CVE DBs ON    (structured CVE lookups only)
#   off    web toolset OFF + CVE DBs OFF   (fully offline — benchmark)
#
# This writes ~/.aunda/external (read by the plugin's cve_lookup) and toggles the `web`
# toolset on Sith's profile (the default Hermes profile).
#
#   scripts/aunda-external.sh {off|cve|full|status}
#
# NOTE: the web-toolset change takes effect in a NEW hermes session (tools load at session
# start). The CVE gate takes effect immediately.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXTERNAL_FILE="${HOME}/.aunda/external"
PROFILE="${AUNDA_PROFILE:-default}"   # Sith runs on the default Hermes profile
HERMES="${HERMES_BIN:-hermes}"

current_mode() {
  local m="${AUNDA_EXTERNAL:-}"
  [ -z "$m" ] && [ -f "$EXTERNAL_FILE" ] && m="$(tr -d '[:space:]' < "$EXTERNAL_FILE")"
  m="$(printf '%s' "${m:-full}" | tr '[:upper:]' '[:lower:]')"
  case "$m" in off|cve|full) echo "$m" ;; *) echo full ;; esac
}

action="${1:-status}"
case "$action" in
  status)
    echo "external mode: $(current_mode)   (file: $EXTERNAL_FILE)"
    exit 0
    ;;
  off|cve|full) ;;
  *)
    echo "usage: $0 {off|cve|full|status}" >&2
    exit 2
    ;;
esac

mkdir -p "$(dirname "$EXTERNAL_FILE")"
printf '%s\n' "$action" > "$EXTERNAL_FILE"
echo "✓ external mode → $action   ($EXTERNAL_FILE)"

# web toolset on Sith's profile (takes effect in a new session)
if command -v "$HERMES" >/dev/null 2>&1; then
  if [ "$action" = "full" ]; then
    "$HERMES" -p "$PROFILE" tools enable web >/dev/null 2>&1 && echo "✓ web toolset: enabled on '$PROFILE'" \
      || echo "… could not toggle web toolset (enable it manually: $HERMES -p $PROFILE tools enable web)"
  else
    "$HERMES" -p "$PROFILE" tools disable web >/dev/null 2>&1 && echo "✓ web toolset: disabled on '$PROFILE'" \
      || echo "… could not toggle web toolset (disable it manually: $HERMES -p $PROFILE tools disable web)"
  fi
  echo "  (web-toolset change applies to a NEW hermes session)"
else
  echo "… '$HERMES' not on PATH; web toolset NOT toggled. Run: $HERMES -p $PROFILE tools $([ "$action" = full ] && echo enable || echo disable) web"
fi

[ "$action" != full ] && echo "⚠ offline/CVE mode: web + general internet lookups are off; cve_lookup still works in 'cve'."
echo "Done. Start a new hermes session for the web-toolset change to take effect."
