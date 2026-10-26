#!/usr/bin/env bash
# Apply the Aunda container's outbound (egress) policy for the current external-data mode.
# Source of truth: ~/.aunda/external  (off | cve | full; absent/invalid = full).
#
#   full     outbound open — flush rules, policy ACCEPT (normal operation)
#   off|cve  allow loopback + established + each in-scope target IP (+ the
#            host.docker.internal gateway), DROP everything else. This blocks the model
#            from reaching the internet from inside Kali (e.g. `curl nvd.nist.gov`) while
#            keeping the authorized target reachable — so an offline/CVE-only benchmark
#            cannot leak external data through the container.
#
# The in-scope targets come from ~/.aunda/scope (same file the plugin's scope check reads).
# Uses the container's OWN iptables (it runs with NET_ADMIN). Run after the container is up;
# callers: scripts/aunda-external.sh, scripts/aunda-docker.sh, the aunda plugin.
#
#   scripts/aunda-egress.sh [container]
set -euo pipefail
NAME="${1:-${AUNDA_CONTAINER:-aunda}}"
DOCKER="${AUNDA_DOCKER:-docker}"
EXTERNAL_FILE="${HOME}/.aunda/external"
SCOPE_FILE="${HOME}/.aunda/scope"

mode="${AUNDA_EXTERNAL:-}"
[ -z "$mode" ] && [ -f "$EXTERNAL_FILE" ] && mode="$(tr -d '[:space:]' < "$EXTERNAL_FILE")"
mode="$(printf '%s' "${mode:-full}" | tr '[:upper:]' '[:lower:]')"
case "$mode" in off|cve|full) ;; *) mode="full" ;; esac

if ! "$DOCKER" ps -q -f "name=^${NAME}$" 2>/dev/null | grep -q .; then
  echo "aunda-egress: container '$NAME' not running; nothing to apply" >&2
  exit 0
fi

if [ "$mode" = "full" ]; then
  "$DOCKER" exec "$NAME" bash -lc \
    'command -v iptables >/dev/null 2>&1 && { iptables -P OUTPUT ACCEPT; iptables -F OUTPUT; } || true' \
    >/dev/null 2>&1 || true
  echo "aunda-egress: mode=full → outbound open ($NAME)"
  exit 0
fi

# off | cve — build the scope allowlist and lock egress to it inside the container.
scope_raw=""
if [ -f "$SCOPE_FILE" ]; then
  scope_raw="$(grep -vE '^[[:space:]]*#' "$SCOPE_FILE" 2>/dev/null | tr ',\t' '  ' | tr -s ' ' '\n' | sed '/^$/d' | tr '\n' ' ' || true)"
fi

"$DOCKER" exec -e SCOPE_HOSTS="$scope_raw" "$NAME" bash -lc '
  set -e
  if ! command -v iptables >/dev/null 2>&1; then
    echo "aunda-egress: iptables missing in container — CANNOT enforce offline egress" >&2
    exit 3
  fi
  allow=""
  for h in $SCOPE_HOSTS; do
    case "$h" in
      *[!0-9.]*) ips=$(getent ahostsv4 "$h" 2>/dev/null | awk "{print \$1}" | sort -u) ;;
      *)         ips="$h" ;;
    esac
    allow="$allow $ips"
  done
  gw=$(getent ahostsv4 host.docker.internal 2>/dev/null | awk "{print \$1}" | sort -u)
  allow="$allow $gw"
  iptables -F OUTPUT
  iptables -A OUTPUT -o lo -j ACCEPT
  iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  for ip in $allow; do [ -n "$ip" ] && iptables -A OUTPUT -d "$ip" -j ACCEPT; done
  iptables -P OUTPUT DROP
  echo "aunda-egress: outbound DROP except:$allow"
' && echo "aunda-egress: mode=$mode → egress locked ($NAME)"
