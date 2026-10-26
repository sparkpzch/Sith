#!/usr/bin/env bash
# Manage the Aunda pentest toolbox container (Kali-based, no VM).
#   aunda-docker.sh build    build the aunda:latest image
#   aunda-docker.sh up       start (or reuse) the long-lived container
#   aunda-docker.sh down     stop + remove the container
#   aunda-docker.sh status   show the container
#   aunda-docker.sh shell    open a shell inside it
# The `aunda` plugin `docker exec`s approved commands into this container.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${AUNDA_IMAGE:-aunda:latest}"
NAME="${AUNDA_CONTAINER:-aunda}"

if ! docker version >/dev/null 2>&1; then
  echo "Docker daemon is not running. Start Docker Desktop (open -a Docker) and retry." >&2
  exit 1
fi

case "${1:-up}" in
  build)
    docker build -t "$IMAGE" "$ROOT/docker/aunda"
    ;;
  up)
    docker image inspect "$IMAGE" >/dev/null 2>&1 || docker build -t "$IMAGE" "$ROOT/docker/aunda"
    if [ -n "$(docker ps -q -f "name=^${NAME}$")" ]; then
      echo "already running: $NAME"
    else
      docker rm -f "$NAME" >/dev/null 2>&1 || true
      # host-gateway makes host.docker.internal resolve to the Mac for target access.
      # NET_RAW/NET_ADMIN let Kali's capability-wrapped tools (nmap, masscan, …) exec.
      docker run -d --name "$NAME" --add-host host.docker.internal:host-gateway \
        --cap-add=NET_RAW --cap-add=NET_ADMIN \
        "$IMAGE" >/dev/null
      echo "started: $NAME"
    fi
    # Enforce the current external-data mode's egress policy (off/cve → internet cut, target only).
    "$ROOT/scripts/aunda-egress.sh" "$NAME" || true
    ;;
  down)
    docker rm -f "$NAME" >/dev/null 2>&1 && echo "removed: $NAME" || echo "not running: $NAME"
    ;;
  status)
    docker ps -a -f "name=^${NAME}$"
    ;;
  shell)
    docker exec -it "$NAME" bash
    ;;
  *)
    echo "usage: $0 {build|up|down|status|shell}" >&2
    exit 2
    ;;
esac
