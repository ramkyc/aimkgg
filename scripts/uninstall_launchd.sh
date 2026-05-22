#!/usr/bin/env bash
# uninstall_launchd.sh
# ────────────────────
# Remove aimkgg launchd agents from ~/Library/LaunchAgents.
# Stops any running processes managed by those agents first.

set -euo pipefail

LAUNCH_AGENTS="${HOME}/Library/LaunchAgents"

echo "Uninstalling aimkgg launchd agents…"
echo ""

for label in com.aimkgg.neo4j com.aimkgg.gateway com.aimkgg.cowork-import com.aimkgg.graphify-import com.aimkgg.perplexity-reminder; do
    PLIST="${LAUNCH_AGENTS}/${label}.plist"
    if [[ -f "${PLIST}" ]]; then
        echo "  Unloading ${label}…"
        launchctl unload "${PLIST}" 2>/dev/null || true
        rm -f "${PLIST}"
        echo "  Removed  ${PLIST}"
    else
        echo "  ${PLIST} — not found, skipping"
    fi
done

echo ""
echo "✓  aimkgg launchd agents uninstalled."
echo ""
echo "   Neo4j container is still running (Docker manages it)."
echo "   To stop Neo4j:  docker compose -f docker/docker-compose.yml stop neo4j"
echo "   To re-install:  bash scripts/install_launchd.sh"
