#!/usr/bin/env bash
# launchd_cowork_import.sh
# ────────────────────────
# Runs at every login via launchd (com.aimkgg.cowork-import).
# Waits for the gateway to be up, then imports any new sessions from:
#   - Claude Cowork  (~/.claude/projects/)
#   - Google Antigravity  (~/.gemini/antigravity/brain/)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
VENV_PYTHON="${PROJECT_DIR}/.venv/bin/python"
GATEWAY_URL="http://localhost:9000"
MAX_WAIT=60   # seconds to wait for gateway

cd "${PROJECT_DIR}"

# ── Source .env ────────────────────────────────────────────────────────────────
if [[ -f "${PROJECT_DIR}/.env" ]]; then
    set -o allexport
    # shellcheck disable=SC1090
    source "${PROJECT_DIR}/.env"
    set +o allexport
fi

# ── Wait for gateway ───────────────────────────────────────────────────────────
echo "[$(date -u +%FT%TZ)] Waiting for gateway at ${GATEWAY_URL}…"
waited=0
until curl -sf "${GATEWAY_URL}/health" >/dev/null 2>&1; do
    if (( waited >= MAX_WAIT )); then
        echo "[$(date -u +%FT%TZ)] Gateway not available after ${MAX_WAIT}s — skipping import." >&2
        exit 0   # exit 0 so launchd doesn't retry immediately
    fi
    sleep 5
    (( waited += 5 ))
done
echo "[$(date -u +%FT%TZ)] Gateway is up."

# ── Cowork import ─────────────────────────────────────────────────────────────
echo "[$(date -u +%FT%TZ)] Starting Cowork session import…"
"${VENV_PYTHON}" "${SCRIPT_DIR}/import_cowork_sessions.py" \
    --scope "global:work"
echo "[$(date -u +%FT%TZ)] Cowork import complete."

# ── Antigravity import ─────────────────────────────────────────────────────────
echo "[$(date -u +%FT%TZ)] Starting Antigravity session import…"
"${VENV_PYTHON}" "${SCRIPT_DIR}/import_antigravity_sessions.py" \
    --scope "global:work"
echo "[$(date -u +%FT%TZ)] Antigravity import complete."
