#!/usr/bin/env bash
# Start Neo4j via Docker Compose and wait until it is ready.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "${SCRIPT_DIR}")"
COMPOSE_FILE="${PROJECT_ROOT}/docker/docker-compose.yml"

echo "Starting Neo4j (Docker Compose)…"
docker compose -f "${COMPOSE_FILE}" up -d neo4j

echo "Waiting for Neo4j to become ready…"
MAX_WAIT=60
ELAPSED=0
until curl -sf http://localhost:7474 > /dev/null 2>&1; do
  if [[ $ELAPSED -ge $MAX_WAIT ]]; then
    echo "ERROR: Neo4j did not become ready within ${MAX_WAIT}s"
    exit 1
  fi
  echo "  …waiting (${ELAPSED}s)"
  sleep 3
  ELAPSED=$((ELAPSED + 3))
done

echo "Neo4j is ready."
echo "  Browser UI: http://localhost:7474"
echo "  Bolt:       bolt://localhost:7687"
echo "  Username:   neo4j"
echo "  Password:   (see NEO4J_PASSWORD in .env)"
