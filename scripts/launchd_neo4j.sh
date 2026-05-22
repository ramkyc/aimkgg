#!/usr/bin/env bash
# launchd_neo4j.sh
# ─────────────────
# Called by the com.aimkgg.neo4j launchd agent at login.
# Waits for Docker Desktop, then brings the Neo4j container up.
#
# This is a one-shot wrapper: Docker manages the container lifecycle
# automatically via `restart: unless-stopped` in docker-compose.yml.
# launchd's KeepAlive is set to false for this agent.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "${SCRIPT_DIR}")"
COMPOSE_FILE="${PROJECT_ROOT}/docker/docker-compose.yml"
LOG_DIR="${PROJECT_ROOT}/logs"

mkdir -p "${LOG_DIR}"

log() { echo "[$(date -Iseconds)] [aimkgg-neo4j] $*"; }

# ── Wait for Docker Desktop ────────────────────────────────────────────────────
log "Waiting for Docker Desktop to become available…"
MAX_WAIT=180   # 3 minutes — Docker Desktop can be slow on first boot
ELAPSED=0
until docker info > /dev/null 2>&1; do
    if [[ $ELAPSED -ge $MAX_WAIT ]]; then
        log "ERROR: Docker Desktop not ready after ${MAX_WAIT}s — giving up."
        log "Start Docker Desktop manually and re-run: bash scripts/start_neo4j.sh"
        exit 1
    fi
    sleep 5
    ELAPSED=$((ELAPSED + 5))
done
log "Docker Desktop is ready."

# ── Bring up Neo4j (idempotent — safe when container is already running) ───────
log "Starting Neo4j container via Docker Compose…"
docker compose -f "${COMPOSE_FILE}" up -d neo4j
log "Neo4j container is up. Bolt: bolt://localhost:7687 | UI: http://localhost:7474"
