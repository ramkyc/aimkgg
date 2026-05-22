#!/usr/bin/env bash
# launchd_gateway.sh
# ──────────────────
# Called by the com.aimkgg.gateway launchd agent at login.
# Waits for Neo4j to be ready, then exec's uvicorn so that launchd
# directly monitors the gateway process (KeepAlive restarts cleanly).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "${SCRIPT_DIR}")"
VENV_PYTHON="${PROJECT_ROOT}/.venv/bin/python"
LOG_DIR="${PROJECT_ROOT}/logs"

mkdir -p "${LOG_DIR}"

log() { echo "[$(date -Iseconds)] [aimkgg-gateway] $*"; }

# ── Load .env ──────────────────────────────────────────────────────────────────
if [[ -f "${PROJECT_ROOT}/.env" ]]; then
    set -a
    # shellcheck disable=SC1091
    source "${PROJECT_ROOT}/.env"
    set +a
else
    log "WARNING: .env not found at ${PROJECT_ROOT}/.env — using defaults"
fi

export PYTHONPATH="${PROJECT_ROOT}"

HOST="${GATEWAY_HOST:-0.0.0.0}"
PORT="${GATEWAY_PORT:-9000}"
LOG_LEVEL="${LOG_LEVEL:-info}"
LOG_LEVEL="$(echo "${LOG_LEVEL}" | tr '[:upper:]' '[:lower:]')"   # lowercase — uvicorn requires it; bash 3.2-safe

# ── Wait for Neo4j HTTP ────────────────────────────────────────────────────────
log "Waiting for Neo4j at http://localhost:7474…"
MAX_WAIT=120
ELAPSED=0
NEO4J_READY=0
until curl -sf http://localhost:7474 > /dev/null 2>&1; do
    if [[ $ELAPSED -ge $MAX_WAIT ]]; then
        log "WARNING: Neo4j not ready after ${MAX_WAIT}s — starting gateway anyway (will retry graph connection internally)"
        break
    fi
    sleep 5
    ELAPSED=$((ELAPSED + 5))
done

if [[ $ELAPSED -lt $MAX_WAIT ]]; then
    log "Neo4j is ready (waited ${ELAPSED}s)."
fi

# ── Exec gateway (replaces this shell — launchd monitors uvicorn directly) ─────
log "Starting AI Memory Gateway on ${HOST}:${PORT} (model log-level: ${LOG_LEVEL})…"
cd "${PROJECT_ROOT}"

exec "${VENV_PYTHON}" -m uvicorn apps.gateway.main:app \
    --host "${HOST}" \
    --port "${PORT}" \
    --log-level "${LOG_LEVEL}"
