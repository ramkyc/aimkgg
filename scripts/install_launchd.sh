#!/usr/bin/env bash
# install_launchd.sh
# ──────────────────
# Install aimkgg launchd agents so Neo4j and the gateway start automatically
# at login on macOS, and Cowork sessions are imported nightly.
#
# What gets installed
# ───────────────────
#   com.aimkgg.neo4j              — one-shot at login, starts the Docker container
#   com.aimkgg.gateway            — persistent, auto-restarts uvicorn if it exits
#   com.aimkgg.cowork-import      — at every login, imports new Cowork sessions
#   com.aimkgg.graphify-import    — WatchPaths on GRAPH_REPORT.md files; fires on graphify rebuild
#   com.aimkgg.perplexity-import  — nightly at 03:00, auto-fetches cookie + exports + imports
#
# Logs land in:  <project>/logs/
#
# Usage
# ─────
#   bash scripts/install_launchd.sh
#
# Uninstall
# ─────────
#   bash scripts/uninstall_launchd.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "${SCRIPT_DIR}")"
LAUNCH_AGENTS="${HOME}/Library/LaunchAgents"
LOG_DIR="${PROJECT_ROOT}/logs"

mkdir -p "${LAUNCH_AGENTS}" "${LOG_DIR}"

# ── Make wrapper scripts executable ───────────────────────────────────────────
chmod +x "${SCRIPT_DIR}/launchd_neo4j.sh"
chmod +x "${SCRIPT_DIR}/launchd_gateway.sh"
chmod +x "${SCRIPT_DIR}/launchd_cowork_import.sh"
chmod +x "${SCRIPT_DIR}/launchd_graphify_import.sh"
chmod +x "${SCRIPT_DIR}/remind_perplexity_export.sh"
chmod +x "${SCRIPT_DIR}/launchd_perplexity_import.sh"

# ── PATH for launchd (minimal environment by default) ─────────────────────────
LAUNCHD_PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# ── Verify docker is findable ──────────────────────────────────────────────────
if ! command -v docker > /dev/null 2>&1; then
    echo "WARNING: 'docker' not found in PATH. Make sure Docker Desktop is installed"
    echo "         before the launchd agents run at login."
fi

# ─────────────────────────────────────────────────────────────────────────────
# 1. com.aimkgg.neo4j  (retries until Docker is ready, then stops)
# ─────────────────────────────────────────────────────────────────────────────
NEO4J_PLIST="${LAUNCH_AGENTS}/com.aimkgg.neo4j.plist"

echo "Writing ${NEO4J_PLIST}…"
cat > "${NEO4J_PLIST}" << PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <!-- Identity -->
    <key>Label</key>
    <string>com.aimkgg.neo4j</string>

    <!-- Command -->
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${SCRIPT_DIR}/launchd_neo4j.sh</string>
    </array>

    <!-- Retry if Docker wasn't ready yet (exit 1); stop once it succeeds (exit 0) -->
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <!-- Wait 60s between retries so Docker has time to finish starting -->
    <key>ThrottleInterval</key>
    <integer>60</integer>

    <!-- Minimal environment — add Docker paths -->
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>${LAUNCHD_PATH}</string>
    </dict>

    <!-- Logs -->
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/neo4j-launchd.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/neo4j-launchd-error.log</string>
</dict>
</plist>
PLIST

# ─────────────────────────────────────────────────────────────────────────────
# 2. com.aimkgg.gateway  (persistent, KeepAlive: true)
# ─────────────────────────────────────────────────────────────────────────────
GATEWAY_PLIST="${LAUNCH_AGENTS}/com.aimkgg.gateway.plist"

echo "Writing ${GATEWAY_PLIST}…"
cat > "${GATEWAY_PLIST}" << PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <!-- Identity -->
    <key>Label</key>
    <string>com.aimkgg.gateway</string>

    <!-- Command — exec in launchd_gateway.sh replaces bash with uvicorn,
         so launchd monitors uvicorn directly and restarts on crash. -->
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${SCRIPT_DIR}/launchd_gateway.sh</string>
    </array>

    <!-- Auto-restart uvicorn if it exits for any reason -->
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>

    <!-- Throttle: wait at least 10s between crash-restart cycles -->
    <key>ThrottleInterval</key>
    <integer>10</integer>

    <!-- Minimal environment -->
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>${LAUNCHD_PATH}</string>
    </dict>

    <!-- Logs -->
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/gateway-launchd.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/gateway-launchd-error.log</string>
</dict>
</plist>
PLIST

# ─────────────────────────────────────────────────────────────────────────────
# 3. com.aimkgg.cowork-import  (at every login, one-shot)
# ─────────────────────────────────────────────────────────────────────────────
COWORK_PLIST="${LAUNCH_AGENTS}/com.aimkgg.cowork-import.plist"

echo "Writing ${COWORK_PLIST}…"
cat > "${COWORK_PLIST}" << PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <!-- Identity -->
    <key>Label</key>
    <string>com.aimkgg.cowork-import</string>

    <!-- Command -->
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${SCRIPT_DIR}/launchd_cowork_import.sh</string>
    </array>

    <!-- Run once at every login — state file prevents re-importing known sessions -->
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <false/>

    <!-- Minimal environment -->
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>${LAUNCHD_PATH}</string>
        <key>HOME</key>
        <string>${HOME}</string>
    </dict>

    <!-- Logs -->
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/cowork-import.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/cowork-import-error.log</string>
</dict>
</plist>
PLIST

# ─────────────────────────────────────────────────────────────────────────────
# 4. com.aimkgg.graphify-import  (WatchPaths — fires on graphify rebuild)
# ─────────────────────────────────────────────────────────────────────────────
GRAPHIFY_PLIST="${LAUNCH_AGENTS}/com.aimkgg.graphify-import.plist"

echo "Writing ${GRAPHIFY_PLIST}…"
cat > "${GRAPHIFY_PLIST}" << PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <!-- Identity -->
    <key>Label</key>
    <string>com.aimkgg.graphify-import</string>

    <!-- Command -->
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${SCRIPT_DIR}/launchd_graphify_import.sh</string>
    </array>

    <!-- Fire whenever any GRAPH_REPORT.md changes (graphify rebuild) -->
    <key>WatchPaths</key>
    <array>
        <string>${HOME}/Developer/fyers_crk/openalgo/graphify-out/GRAPH_REPORT.md</string>
        <string>${HOME}/Developer/fyers_cs/openalgo/graphify-out/GRAPH_REPORT.md</string>
        <string>${HOME}/Developer/options_data/graphify-out/GRAPH_REPORT.md</string>
        <string>${HOME}/Developer/aimkgg/graphify-out/GRAPH_REPORT.md</string>
        <string>${HOME}/Developer/research/graphify-out/GRAPH_REPORT.md</string>
    </array>

    <!-- Also run once at login to pick up any graphs rebuilt while the agent was unloaded -->
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <false/>

    <!-- Throttle: don't re-fire more than once every 30s (graphify can write multiple times) -->
    <key>ThrottleInterval</key>
    <integer>30</integer>

    <!-- Environment -->
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>${LAUNCHD_PATH}</string>
        <key>HOME</key>
        <string>${HOME}</string>
    </dict>

    <!-- Logs -->
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/graphify-import.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/graphify-import-error.log</string>
</dict>
</plist>
PLIST

# ─────────────────────────────────────────────────────────────────────────────
# 5. com.aimkgg.perplexity-import  (nightly at 03:00 — auto cookie fetch + import)
# ─────────────────────────────────────────────────────────────────────────────
PPLX_PLIST="${LAUNCH_AGENTS}/com.aimkgg.perplexity-import.plist"

echo "Writing ${PPLX_PLIST}…"
cat > "${PPLX_PLIST}" << PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.aimkgg.perplexity-import</string>

    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${SCRIPT_DIR}/launchd_perplexity_import.sh</string>
    </array>

    <key>WorkingDirectory</key>
    <string>${PROJECT_ROOT}</string>

    <!-- Daily at 10:00 local time -->
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>10</integer>
        <key>Minute</key>
        <integer>0</integer>
    </dict>

    <!-- One-shot: do not restart -->
    <key>KeepAlive</key>
    <false/>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>${LAUNCHD_PATH}</string>
        <key>HOME</key>
        <string>${HOME}</string>
        <key>USER</key>
        <string>$(id -un)</string>
    </dict>

    <key>StandardOutPath</key>
    <string>${LOG_DIR}/perplexity-import.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/perplexity-import.log</string>
</dict>
</plist>
PLIST

# ── Copy db-watcher plist (static, hardcoded paths) ───────────────────────────
WATCHER_PLIST="${LAUNCH_AGENTS}/com.aimkgg.db-watcher.plist"
cp "${PROJECT_ROOT}/launchd/com.aimkgg.db-watcher.plist" "${WATCHER_PLIST}"
echo "Copied com.aimkgg.db-watcher.plist to ${LAUNCH_AGENTS}"

# ── Unload existing agents (suppress errors if not loaded) ────────────────────
launchctl unload "${NEO4J_PLIST}"       2>/dev/null || true
launchctl unload "${GATEWAY_PLIST}"     2>/dev/null || true
launchctl unload "${COWORK_PLIST}"      2>/dev/null || true
launchctl unload "${GRAPHIFY_PLIST}"    2>/dev/null || true
launchctl unload "${PPLX_PLIST}"        2>/dev/null || true
launchctl unload "${WATCHER_PLIST}"     2>/dev/null || true

# ── Load all agents ───────────────────────────────────────────────────────────
echo "Loading com.aimkgg.neo4j…"
launchctl load "${NEO4J_PLIST}"

echo "Loading com.aimkgg.gateway…"
launchctl load "${GATEWAY_PLIST}"

echo "Loading com.aimkgg.db-watcher…"
launchctl load "${WATCHER_PLIST}"

echo "Loading com.aimkgg.cowork-import…"
launchctl load "${COWORK_PLIST}"

echo "Loading com.aimkgg.graphify-import…"
launchctl load "${GRAPHIFY_PLIST}"

echo "Loading com.aimkgg.perplexity-import…"
launchctl load "${PPLX_PLIST}"

echo ""
echo "✓  aimkgg launchd agents installed and loaded."
echo ""
echo "   Core agents:"
echo "     com.aimkgg.neo4j            — one-shot at login (starts Neo4j Docker container)"
echo "     com.aimkgg.gateway          — persistent, auto-restarts on crash (port 9000)"
echo "     com.aimkgg.db-watcher       — persistent, polls Hermes/Opencode/Codex every 30s"
echo "     com.aimkgg.cowork-import    — at every login, imports new Cowork sessions"
echo ""
echo "   Auxiliary agents:"
echo "     com.aimkgg.graphify-import    — WatchPaths on GRAPH_REPORT.md, fires on graphify rebuild"
echo "     com.aimkgg.perplexity-import  — nightly at 03:00, auto-fetches cookie + exports + imports"
echo ""
echo "   Logs:"
echo "     ${LOG_DIR}/neo4j-launchd.log"
echo "     ${LOG_DIR}/gateway-launchd.log"
echo "     ${LOG_DIR}/watcher.log"
echo "     ${LOG_DIR}/cowork-import.log"
echo "     ${LOG_DIR}/graphify-import.log"
echo "     ${LOG_DIR}/perplexity-import.log"
echo ""
echo "   Manage everything:"
echo "     ./scripts/aimkgg.sh status   # check all services"
echo "     ./scripts/aimkgg.sh restart  # force-restart all core services"
echo "     ./scripts/aimkgg.sh logs     # tail gateway log"
echo ""
echo "   Or use launchctl directly:"
echo "     launchctl list | grep aimkgg"
echo "     bash scripts/uninstall_launchd.sh   # remove all agents"
