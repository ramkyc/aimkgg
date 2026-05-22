#!/usr/bin/env bash
# Start the AI Memory Gateway FastAPI server.
# Assumes:
#   - Neo4j is running (run start_neo4j.sh first)
#   - .env exists (copy from .env.example and fill in values)
# Note: uses the project venv directly — no need to activate it first.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "${SCRIPT_DIR}")"

cd "${PROJECT_ROOT}"

if [[ ! -f ".env" ]]; then
  echo "ERROR: .env not found. Copy .env.example to .env and set your values."
  exit 1
fi

export PYTHONPATH="${PROJECT_ROOT}"

# Source .env so shell vars like GATEWAY_PORT are available to this script
set -a
source "${PROJECT_ROOT}/.env"
set +a

HOST="${GATEWAY_HOST:-0.0.0.0}"
PORT="${GATEWAY_PORT:-8000}"
LOG="${LOG_LEVEL:-info}"
LOG="$(echo "${LOG}" | tr '[:upper:]' '[:lower:]')"   # lowercase — uvicorn requires it; bash 3.2-safe

VENV_PYTHON="${PROJECT_ROOT}/.venv/bin/python"
if [[ ! -x "${VENV_PYTHON}" ]]; then
  echo "ERROR: venv not found at ${PROJECT_ROOT}/.venv — run: python3 -m venv .venv && pip install -r requirements.txt"
  exit 1
fi

echo "Starting AI Memory Gateway on ${HOST}:${PORT}…"
"${VENV_PYTHON}" -m uvicorn apps.gateway.main:app \
  --host "${HOST}" \
  --port "${PORT}" \
  --log-level "${LOG}"
