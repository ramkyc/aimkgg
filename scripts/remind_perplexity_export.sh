#!/usr/bin/env bash
# remind_perplexity_export.sh
# ────────────────────────────
# Called monthly by launchd (com.aimkgg.perplexity-reminder).
# Prints a reminder to the log and sends a macOS notification.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
LOG_DIR="${PROJECT_DIR}/logs"
mkdir -p "${LOG_DIR}"

LOG="${LOG_DIR}/perplexity-reminder.log"

echo "[$(date -u +%FT%TZ)] Monthly Perplexity export reminder" | tee -a "${LOG}"
echo "[$(date -u +%FT%TZ)] Steps:" | tee -a "${LOG}"
echo "  1. Go to https://www.perplexity.ai → Settings → Export threads" | tee -a "${LOG}"
echo "  2. Download the export file to ~/Downloads/" | tee -a "${LOG}"
echo "  3. Run: python scripts/import_perplexity_export.py --input ~/Downloads/<export-file>" | tee -a "${LOG}"
echo "" | tee -a "${LOG}"

# macOS notification (works without terminal focus)
osascript -e 'display notification "Go to perplexity.ai → Settings → Export threads, then run: python scripts/import_perplexity_export.py" with title "aimkgg: Time to sync Perplexity" sound name "Ping"' 2>/dev/null || true
