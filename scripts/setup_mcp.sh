#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# setup_mcp.sh — wire the AI Memory Gateway into Claude Desktop
#
# What it does:
#   1. Installs the mcp package into the project venv
#   2. Makes start_mcp.sh executable
#   3. Patches ~/Library/Application Support/Claude/claude_desktop_config.json
#      to register the ai-memory-gateway MCP server
#   4. Prints next steps
#
# Usage:
#   cd ~/Developer/aimkgg
#   ./scripts/setup_mcp.sh
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${PROJECT_ROOT}/.venv"
MCP_SERVER="${PROJECT_ROOT}/connectors/mcp/mcp_server.py"
START_SCRIPT="${PROJECT_ROOT}/scripts/start_mcp.sh"
CLAUDE_CONFIG_DIR="${HOME}/Library/Application Support/Claude"
CLAUDE_CONFIG="${CLAUDE_CONFIG_DIR}/claude_desktop_config.json"

echo "── AI Memory Gateway MCP Setup ────────────────────────────────────────"
echo "Project root : ${PROJECT_ROOT}"
echo "Gateway URL  : http://localhost:9000"
echo ""

# ── 1. Install mcp package ───────────────────────────────────────────────────
echo "[1/3] Installing mcp package into venv..."
uv pip install --quiet 'mcp>=1.3.0' --python "${VENV}/bin/python"
echo "      ✓ mcp installed ($(${VENV}/bin/python -c 'import importlib.metadata; print(importlib.metadata.version("mcp"))' 2>/dev/null || echo "ok"))"

# ── 2. Make scripts executable ───────────────────────────────────────────────
chmod +x "${START_SCRIPT}"
echo "[2/3] ✓ start_mcp.sh is executable"

# ── 3. Patch Claude Desktop config ───────────────────────────────────────────
echo "[3/3] Patching Claude Desktop config..."
mkdir -p "${CLAUDE_CONFIG_DIR}"

# The entry we want to add / overwrite
MCP_ENTRY=$(cat <<EOF
{
  "command": "${VENV}/bin/python",
  "args": ["${MCP_SERVER}"],
  "env": {
    "GATEWAY_URL": "http://localhost:9000",
    "MCP_APP_ID": "claude-desktop",
    "PYTHONPATH": "${PROJECT_ROOT}"
  }
}
EOF
)

if [[ ! -f "${CLAUDE_CONFIG}" ]]; then
    # No config yet — create a fresh one
    echo "{\"mcpServers\": {\"ai-memory-gateway\": ${MCP_ENTRY}}}" \
        | python3 -m json.tool > "${CLAUDE_CONFIG}"
    echo "      ✓ Created ${CLAUDE_CONFIG}"
else
    # Config exists — merge our entry in using Python
    python3 - <<PYEOF
import json, sys

config_path = "${CLAUDE_CONFIG}"
with open(config_path) as f:
    config = json.load(f)

config.setdefault("mcpServers", {})
config["mcpServers"]["ai-memory-gateway"] = json.loads('''${MCP_ENTRY}''')

with open(config_path, "w") as f:
    json.dump(config, f, indent=2)
    f.write("\n")

print("      ✓ Updated", config_path)
PYEOF
fi

echo ""
echo "── Setup complete ──────────────────────────────────────────────────────"
echo ""
echo "Next steps:"
echo "  1. Make sure the gateway is running:  ./scripts/start_gateway.sh"
echo "  2. Restart Claude Desktop (Cmd+Q, then reopen)"
echo "  3. In Claude Desktop → Settings → Developer, verify 'ai-memory-gateway'"
echo "     appears with a green status dot."
echo "  4. Add the memory system prompt to your Claude Desktop Project"
echo "     (see connectors/mcp/SYSTEM_PROMPT.md)"
echo ""
echo "Test without restarting:"
echo "  echo '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\",\"params\":{}}' \\"
echo "    | GATEWAY_URL=http://localhost:9000 PYTHONPATH=${PROJECT_ROOT} \\"
echo "      ${VENV}/bin/python ${MCP_SERVER}"
