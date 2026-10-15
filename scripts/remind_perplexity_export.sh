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
echo "  1. Run the Perplexity export script to fetch your history:" | tee -a "${LOG}"
echo "     python scripts/perplexity_export.py --output ~/Downloads/pplx_export.json --fetch-full" | tee -a "${LOG}"
echo "  2. Import the exported JSON file into the gateway:" | tee -a "${LOG}"
echo "     python scripts/import_transcripts.py --source perplexity-json --file ~/Downloads/pplx_export.json" | tee -a "${LOG}"
echo "" | tee -a "${LOG}"

# macOS notification (works without terminal focus)
osascript -e 'display notification "Run perplexity_export.py and import_transcripts.py to sync your Perplexity history" with title "aimkgg: Time to sync Perplexity" sound name "Ping"' 2>/dev/null || true
