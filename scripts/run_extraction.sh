#!/usr/bin/env bash
# Manually trigger one extraction pass (useful for debugging / re-processing).
# The extraction worker also runs automatically inside the gateway process.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "${SCRIPT_DIR}")"
cd "${PROJECT_ROOT}"

if [[ ! -f ".env" ]]; then
  echo "ERROR: .env not found."
  exit 1
fi

export PYTHONPATH="${PROJECT_ROOT}"

"${PROJECT_ROOT}/.venv/bin/python" -c "
import asyncio, os
from dotenv import load_dotenv
load_dotenv()

from data.db import TranscriptStore
from apps.retriever.graph_client import GraphClient
from apps.workers.extraction_worker import ExtractionWorker

async def run():
    db = TranscriptStore()
    await db.initialise()
    gc = GraphClient()
    try:
        await gc.connect()
    except Exception as e:
        print(f'Warning: graph not connected ({e}) — episodes will not be written')
    worker = ExtractionWorker(db=db, graph_client=gc)
    await worker._process_batch()
    await gc.close()
    print('Extraction pass complete.')

asyncio.run(run())
"
