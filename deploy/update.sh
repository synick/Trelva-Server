#!/usr/bin/env bash
# Pull the latest image and restart the dashboard if it changed.
#
#   bash deploy/update.sh            # update if a newer image is published
#   bash deploy/update.sh --force    # restart even if the image is the same
#
# Run in the folder with docker-compose.yml. Your .env and the data volume are
# kept. The auto-update timer (deploy/install-auto-update.sh) runs this every 10 minutes.
set -euo pipefail

cd "$(dirname "$0")/.."
FORCE=0
[ "${1:-}" = "--force" ] && FORCE=1

log() { echo "$(date '+%F %T')  $*"; }

# One update at a time (the timer and a manual run could overlap).
exec 9>"${TMPDIR:-/tmp}/pico-dash-update.lock"
if ! flock -n 9; then
    log "Another update is already running."
    exit 0
fi

DOCKER="docker"
docker info >/dev/null 2>&1 || DOCKER="sudo docker"

image_id() {
    local ref
    ref=$($DOCKER compose config --images | head -1)
    $DOCKER image inspect --format '{{.Id}}' "$ref" 2>/dev/null || true
}

BEFORE=$(image_id)
if ! $DOCKER compose pull --quiet; then
    log "Couldn't pull the image (offline?). Keeping the current one."
    exit 0
fi
AFTER=$(image_id)
RUNNING=$($DOCKER inspect --format '{{.Image}}' pico-dash 2>/dev/null || true)

if [ "$BEFORE" = "$AFTER" ] && [ "$RUNNING" = "$AFTER" ] && [ "$FORCE" = 0 ]; then
    log "Up to date."
    exit 0
fi

log "Starting the new image ..."
$DOCKER compose up -d --remove-orphans

PORT=$( (grep -E '^PORT=' .env 2>/dev/null || true) | tail -1 | cut -d= -f2)
PORT=${PORT:-8080}
for _ in $(seq 1 30); do
    if VERSION=$(curl -fsS "http://127.0.0.1:${PORT}/api/health" 2>/dev/null); then
        log "Running: $(echo "$VERSION" | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p')"
        $DOCKER image prune -f >/dev/null 2>&1 || true
        exit 0
    fi
    sleep 2
done
log "The dashboard didn't answer on port ${PORT} within a minute: check 'docker compose logs'."
exit 1
