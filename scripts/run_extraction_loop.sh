#!/usr/bin/env bash
set -euo pipefail

# Navigate to the project root directory
cd "$(dirname "${BASH_SOURCE[0]}")/.."

while true; do
  REMAINING=$(sqlite3 data/sqlite/transcripts.db "SELECT COUNT(*) FROM events WHERE extracted = 0;")
  
  if [ "$REMAINING" -eq 0 ]; then
    echo "✓ Success! The extraction queue is completely empty."
    break
  fi
  
  echo "Remaining events in queue: $REMAINING. Running extraction batch..."
  bash scripts/run_extraction.sh
  sleep 35
done