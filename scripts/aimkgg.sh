#!/usr/bin/env bash
# scripts/aimkgg.sh — manage all aimkgg services as a single unit
#
# Usage:
#   ./scripts/aimkgg.sh start
#   ./scripts/aimkgg.sh stop
#   ./scripts/aimkgg.sh restart
#   ./scripts/aimkgg.sh status
#   ./scripts/aimkgg.sh logs [gateway|watcher|cowork|neo4j|perplexity|all]
#   ./scripts/aimkgg.sh pplx   — run the Perplexity import pipeline right now
#
# Services managed (in dependency order):
#   com.aimkgg.neo4j              — Neo4j Docker container
#   com.aimkgg.gateway            — FastAPI on port 9000
#   com.aimkgg.db-watcher         — Hermes/Opencode/Codex SQLite watcher
#   com.aimkgg.cowork-import      — at-login Cowork session importer
#   com.aimkgg.perplexity-import  — nightly Perplexity export + import (03:00)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
GATEWAY_URL="http://localhost:9000"

# Ordered for start (deps first) and reverse for stop
START_ORDER=(
    "com.aimkgg.neo4j"
    "com.aimkgg.gateway"
    "com.aimkgg.db-watcher"
    "com.aimkgg.cowork-import"
    "com.aimkgg.perplexity-import"
)

_service_pid() {
    # 'launchctl list' (no args) prints:  PID  Status  Label
    # PID is '-' when the service is loaded but not running.
    launchctl list 2>/dev/null | awk -v svc="$1" '$3 == svc { print $1 }'
}

_service_status() {
    local svc="$1"
    local row
    # Read the full row: col1=PID (or -), col2=LastExitStatus, col3=Label
    row=$(launchctl list 2>/dev/null | awk -v svc="$svc" '$3 == svc { print }')
    if [[ -z "$row" ]]; then
        echo "not loaded"
        return
    fi
    local pid exit_code
    pid=$(echo "$row" | awk '{print $1}')
    exit_code=$(echo "$row" | awk '{print $2}')
    if [[ "$pid" != "-" && -n "$pid" ]]; then
        echo "running (pid $pid)"
    else
        echo "loaded, not running (last exit: $exit_code)"
    fi
}

cmd_start() {
    echo "Starting aimkgg services..."
    for svc in "${START_ORDER[@]}"; do
        printf "  %-40s" "$svc"
        launchctl start "$svc" 2>/dev/null && echo "started" || echo "already running / one-shot"
    done
    echo ""
    echo "Waiting for gateway to come up..."
    for i in $(seq 1 15); do
        if curl -sf "$GATEWAY_URL/health" >/dev/null 2>&1; then
            echo "Gateway is up."
            break
        fi
        sleep 1
    done
    cmd_status
}

cmd_stop() {
    echo "Stopping aimkgg services..."
    # Stop in reverse order
    for (( i=${#START_ORDER[@]}-1; i>=0; i-- )); do
        local svc="${START_ORDER[$i]}"
        printf "  %-40s" "$svc"
        launchctl stop "$svc" 2>/dev/null && echo "stopped" || echo "already stopped"
    done
}

cmd_restart() {
    echo "Force-restarting aimkgg services..."
    local uid
    uid=$(id -u)

    # Phase 1: signal all services to stop (reverse order, non-blocking)
    echo "  Stopping..."
    for (( i=${#START_ORDER[@]}-1; i>=0; i-- )); do
        local svc="${START_ORDER[$i]}"
        launchctl stop "$svc" 2>/dev/null || true
    done
    sleep 2   # give processes time to exit

    # Phase 2: start all services (dependency order, non-blocking)
    echo "  Starting..."
    for svc in "${START_ORDER[@]}"; do
        printf "  %-40s" "$svc"
        launchctl start "$svc" 2>/dev/null && echo "ok" || echo "skipped (not loaded — run install_launchd.sh)"
    done

    echo ""
    echo "  Waiting for gateway (up to 30s)..."
    for i in $(seq 1 30); do
        if curl -sf "$GATEWAY_URL/health" >/dev/null 2>&1; then
            echo "  Gateway is up."
            break
        fi
        sleep 1
        [[ $i -eq 30 ]] && echo "  Gateway did not respond — check: ./scripts/aimkgg.sh logs"
    done

    echo ""
    cmd_status
}

cmd_status() {
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    echo " aimkgg service status"
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    for svc in "${START_ORDER[@]}"; do
        local st
        st=$(_service_status "$svc")
        printf "  %-40s %s\n" "$svc" "$st"
    done
    echo ""
    echo " Gateway health:"
    local health
    health=$(curl -sf "$GATEWAY_URL/health" 2>/dev/null) || health='{"status":"unreachable"}'
    echo "$health" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    print(f'  status={d[\"status\"]}  graph={d.get(\"graph\",\"?\")}  db={d.get(\"db\",\"?\")}')
except Exception:
    print('  (could not parse health response)')
" 2>/dev/null || echo "  (gateway unreachable)"
    echo ""
    echo " Admin dashboard: $GATEWAY_URL/admin"
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
}

cmd_logs() {
    local service="${1:-gateway}"
    cd "$PROJECT_DIR"
    case "$service" in
        gateway)    tail -f logs/gateway-launchd.log ;;
        watcher)    tail -f logs/watcher.log ;;
        cowork)     tail -f logs/cowork-import.log ;;
        neo4j)      tail -f logs/neo4j-launchd.log ;;
        perplexity) tail -f logs/perplexity-import.log ;;
        all)        tail -f logs/gateway-launchd.log logs/watcher.log logs/cowork-import.log logs/perplexity-import.log ;;
        *)
            echo "Unknown service: $service"
            echo "Options: gateway, watcher, cowork, neo4j, perplexity, all"
            exit 1
            ;;
    esac
}

cmd_pplx() {
    echo "Running Perplexity import pipeline now…"
    bash "${SCRIPT_DIR}/launchd_perplexity_import.sh"
}

case "${1:-}" in
    start)   cmd_start ;;
    stop)    cmd_stop ;;
    restart) cmd_restart ;;
    status)  cmd_status ;;
    logs)    cmd_logs "${2:-}" ;;
    pplx)    cmd_pplx ;;
    *)
        echo "Usage: $(basename "$0") {start|stop|restart|status|logs [gateway|watcher|cowork|neo4j|perplexity|all]|pplx}"
        echo ""
        echo "  start    — start all services (in dependency order)"
        echo "  stop     — stop all services (in reverse order)"
        echo "  restart  — force-kill and restart all services"
        echo "  status   — show PID / last-exit for each service + gateway health"
        echo "  logs     — tail logs (default: gateway)"
        echo "  pplx     — run Perplexity import pipeline right now (fetch cookie → export → import)"
        exit 1
        ;;
esac
