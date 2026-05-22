#!/usr/bin/env bash
# launchd_graphify_import.sh
# ──────────────────────────
# Wrapper invoked by the com.aimkgg.graphify-import launchd agent.
# Waits for the gateway to be reachable, then runs import_graphify.py.
#
# Triggered by launchd WatchPaths on GRAPH_REPORT.md files — fires
# automatically whenever graphify rebuilds any of the watched graphs.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
LOG_FILE="$PROJECT_ROOT/logs/graphify-import.log"
GATEWAY_URL="${GATEWAY_URL:-http://localhost:9000}"
MAX_WAIT=60   # seconds to wait for gateway before giving up

mkdir -p "$PROJECT_ROOT/logs"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_FILE"; }

log "graphify-import triggered"

# ── Wait for gateway ───────────────────────────────────────────────────────────
elapsed=0
until curl -sf "$GATEWAY_URL/health" > /dev/null 2>&1; do
    if [ $elapsed -ge $MAX_WAIT ]; then
        log "ERROR: gateway not reachable after ${MAX_WAIT}s — aborting"
        exit 1
    fi
    sleep 5
    elapsed=$((elapsed + 5))
done
log "Gateway reachable"

# ── Run importer ───────────────────────────────────────────────────────────────
cd "$PROJECT_ROOT"
log "Running import_graphify.py"
uv run python scripts/import_graphify.py --gateway "$GATEWAY_URL" \
    >> "$LOG_FILE" 2>&1 && log "import_graphify.py completed successfully" \
    || log "import_graphify.py exited with error $?"
