#!/usr/bin/env bash
# Unlock / lock Aunda auto-approve.
#   aunda-autoapprove.sh on [minutes]   authenticate via sudo, unlock for N min (default 15)
#   aunda-autoapprove.sh off            relock now
#   aunda-autoapprove.sh status         show remaining time
#
# "on" runs `sudo -v`, so YOU type your password into sudo's own prompt in this terminal —
# this script never sees, stores, logs or transmits it. It only writes a token holding an
# expiry time. While the token is valid, aunda_run_command runs approved commands WITHOUT a
# per-command prompt; the in-scope allowlist and the audit log still apply to every command.
set -euo pipefail
TOKEN="$HOME/.aunda/autoapprove"

case "${1:-status}" in
  on)
    mins="${2:-15}"
    [[ "$mins" =~ ^[0-9]+$ ]] || { echo "minutes must be a number" >&2; exit 2; }
    sudo -v   # OS prompt in THIS terminal; nothing is captured
    mkdir -p "$(dirname "$TOKEN")"
    python3 -c "import time,sys; open(sys.argv[1],'w').write(str(time.time()+int(sys.argv[2])*60))" "$TOKEN" "$mins"
    echo "auto-approve ON for ${mins} min (scope + audit still enforced)"
    ;;
  off)
    rm -f "$TOKEN"
    echo "auto-approve OFF"
    ;;
  status)
    if [[ -f "$TOKEN" ]] && python3 -c "import time,sys; sys.exit(0 if time.time()<float(open(sys.argv[1]).read()) else 1)" "$TOKEN" 2>/dev/null; then
      left=$(python3 -c "import time,sys; print(int(float(open(sys.argv[1]).read())-time.time()))" "$TOKEN")
      echo "auto-approve ON (${left}s left)"
    else
      echo "auto-approve OFF"
    fi
    ;;
  *)
    echo "usage: $0 {on [minutes]|off|status}" >&2
    exit 2
    ;;
esac
