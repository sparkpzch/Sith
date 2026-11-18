#!/usr/bin/env bash
# Unlock / lock Aunda auto-approve.
#   aunda-autoapprove.sh on [minutes]   unlock until off (default 0), or for N min
#   aunda-autoapprove.sh off            relock now
#   aunda-autoapprove.sh status         show remaining time
#
# "on" runs `sudo -v`, so YOU type your password into sudo's own prompt in this terminal —
# this script never sees, stores, logs or transmits it. It only writes a token holding an
# expiry time or "unlimited". While valid, aunda_vm_run runs approved commands WITHOUT a
# per-command prompt; the in-scope allowlist and the audit log still apply to every command.
set -euo pipefail
TOKEN="$HOME/.aunda/autoapprove"

case "${1:-status}" in
  on)
    mins="${2:-0}"
    [[ "$mins" =~ ^[0-9]+$ ]] || { echo "minutes must be a number" >&2; exit 2; }
    if [[ "$mins" == 0 ]] && [[ -f "$TOKEN" ]] && [[ "$(cat "$TOKEN")" == unlimited ]]; then
      echo "auto-approve already ON until off (scope + audit still enforced)"
      exit 0
    fi
    sudo -p "[ใส่รหัสผ่าน Mac ไม่ใช่ VM] Password for %u on Mac: " -v
    mkdir -p "$(dirname "$TOKEN")"
    python3 -c "import time,sys; n=int(sys.argv[2]); open(sys.argv[1],'w').write('unlimited' if n==0 else str(time.time()+n*60))" "$TOKEN" "$mins"
    if (( 10#$mins == 0 )); then
      echo "auto-approve ON until off (scope + audit still enforced)"
    else
      echo "auto-approve ON for ${mins} min (scope + audit still enforced)"
    fi
    ;;
  off)
    rm -f "$TOKEN"
    echo "auto-approve OFF"
    ;;
  status)
    if [[ -f "$TOKEN" ]] && [[ "$(cat "$TOKEN")" == unlimited ]]; then
      echo "auto-approve ON until off"
    elif [[ -f "$TOKEN" ]] && python3 -c "import time,sys; sys.exit(0 if time.time()<float(open(sys.argv[1]).read()) else 1)" "$TOKEN" 2>/dev/null; then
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
