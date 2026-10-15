#!/usr/bin/env bash
# launchd_perplexity_import.sh
# ────────────────────────────
# Nightly pipeline (com.aimkgg.perplexity-import):
#   1. Extract the Perplexity session cookie from Chrome → writes PPLX_COOKIE to .env
#   2. Export full Perplexity history via the internal API
#   3. Import the export into the memory gateway (scope mapping from config/scopes.yaml)
#
# Replaces the old monthly reminder (com.aimkgg.perplexity-reminder).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
VENV_PYTHON="${PROJECT_DIR}/.venv/bin/python"
GATEWAY_URL="http://localhost:9000"
EXPORT_FILE="${PROJECT_DIR}/data/pplx_export.json"
LOG_DIR="${PROJECT_DIR}/logs"
MAX_WAIT=120   # seconds to wait for gateway

mkdir -p "${LOG_DIR}" "$(dirname "${EXPORT_FILE}")"

log() { echo "[$(date -u +%FT%TZ)] $*"; }

# ── Source .env (skip PPLX_COOKIE — may be unquoted from old format) ──────────
_source_env() {
    local env_file="$1"
    [[ -f "$env_file" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        # Skip blanks, comments, and the cookie line (loaded separately below)
        [[ "$line" =~ ^[[:space:]]*# ]] && continue
        [[ -z "${line// }" ]] && continue
        [[ "$line" =~ ^PPLX_COOKIE= ]] && continue
        export "$line" 2>/dev/null || true
    done < "$env_file"
}
_source_env "${PROJECT_DIR}/.env"

# ── 1. Fetch cookie from Chrome ────────────────────────────────────────────────
log "Step 1/3 — Fetching Perplexity cookie from Chrome…"
"${VENV_PYTHON}" "${SCRIPT_DIR}/fetch_perplexity_cookie.py" --env "${PROJECT_DIR}/.env"

# Extract PPLX_COOKIE safely via Python (value contains semicolons — can't source naively)
PPLX_COOKIE=$(
    "${VENV_PYTHON}" -c "
import re, pathlib, sys
text = pathlib.Path('${PROJECT_DIR}/.env').read_text()
m = re.search(r\"^PPLX_COOKIE='?([^'\\n]+)'?\", text, re.MULTILINE)
print(m.group(1) if m else '', end='')
"
)
export PPLX_COOKIE

if [[ -z "${PPLX_COOKIE:-}" ]]; then
    log "ERROR: PPLX_COOKIE is empty after cookie fetch — aborting." >&2
    exit 1
fi
log "  Cookie loaded (${#PPLX_COOKIE} chars)."

# ── 2. Export Perplexity history ───────────────────────────────────────────────
log "Step 2/3 — Exporting Perplexity history…"
"${VENV_PYTHON}" "${SCRIPT_DIR}/perplexity_export.py" \
    --output "${EXPORT_FILE}" \
    --fetch-full
log "  Export written to ${EXPORT_FILE}."

# ── 3. Wait for gateway ────────────────────────────────────────────────────────
log "Step 3/3 — Waiting for gateway at ${GATEWAY_URL}…"
waited=0
until curl -sf "${GATEWAY_URL}/health" >/dev/null 2>&1; do
    if (( waited >= MAX_WAIT )); then
        log "ERROR: Gateway not available after ${MAX_WAIT}s — aborting import." >&2
        exit 1
    fi
    sleep 5
    (( waited += 5 ))
done
log "  Gateway is up."

# ── 4. Import into memory graph ────────────────────────────────────────────────
log "  Importing ${EXPORT_FILE} into memory graph…"
"${VENV_PYTHON}" "${SCRIPT_DIR}/import_transcripts.py" \
    --source perplexity-json \
    --file "${EXPORT_FILE}" \
    --batch-size 5
# batch-size 5: graphiti extraction per turn is slow; 20 (default) causes 60s timeouts.
# Omit --scope to let config/scopes.yaml map each Perplexity Space to its scope.

log "Perplexity nightly import complete."
