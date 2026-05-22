#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# start_mcp.sh — launch the AI Memory Gateway MCP server
#
# Claude Desktop calls this automatically via claude_desktop_config.json.
# You normally do NOT need to run this manually — Claude Desktop starts it.
#
# To test manually:
#   ./scripts/start_mcp.sh
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${PROJECT_ROOT}/.venv"
MCP_SERVER="${PROJECT_ROOT}/connectors/mcp/mcp_server.py"

# Load .env so GATEWAY_URL, MCP_APP_ID etc. are available
if [[ -f "${PROJECT_ROOT}/.env" ]]; then
    set -a
    # shellcheck disable=SC1091
    source "${PROJECT_ROOT}/.env"
    set +a
fi

export GATEWAY_URL="${GATEWAY_URL:-http://localhost:9000}"
export MCP_APP_ID="${MCP_APP_ID:-claude-desktop}"
export PYTHONPATH="${PROJECT_ROOT}"

exec "${VENV}/bin/python" "${MCP_SERVER}"
