"""
main.py
───────
FastAPI application entry point for the AI Memory Knowledge Graph Gateway.

Startup sequence:
  1. Load .env settings
  2. Initialise SQLite transcript store (creates tables if missing)
  3. Connect GraphClient to Neo4j / Graphiti
  4. Register routes
  5. Start listening on localhost:8000

Shutdown sequence:
  1. Flush pending extraction queue
  2. Close GraphClient (closes Neo4j driver)
  3. Close HTTP client pool
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import structlog
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# Load .env before any os.environ reads
load_dotenv(Path(__file__).parents[2] / ".env")

from apps.gateway.router import router
from apps.retriever.graph_client import GraphClient
from apps.retriever.transcript_search import TranscriptSearch
from apps.workers.extraction_worker import ExtractionWorker
from data.db import TranscriptStore   # noqa: E402  (created in task 5)

# ── Logging ────────────────────────────────────────────────────────────────────
log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=log_level)
logger = structlog.get_logger(__name__)


# ── Lifespan ───────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage startup and graceful shutdown of shared resources."""
    logger.info("Starting AI Memory Gateway…")

    # SQLite transcript store
    db_path = os.environ.get("SQLITE_PATH", "data/sqlite/transcripts.db")
    db = TranscriptStore(db_path)
    await db.initialise()
    app.state.db = db
    logger.info("SQLite store ready at %s", db_path)

    # Graphiti / Neo4j graph client
    try:
        graph_client = GraphClient()
        await graph_client.connect()
        logger.info("Graph client connected to Neo4j")
    except Exception as exc:
        logger.warning("Graph client startup failed (%s) — running without graph memory", exc)
        # Create a bare no-op client so the rest of the app can reference it safely
        graph_client = GraphClient.__new__(GraphClient)
        graph_client._graphiti = None
    app.state.graph_client = graph_client

    # Transcript semantic search
    app.state.transcript_search = TranscriptSearch(db_path=db_path)

    # Shared async HTTP client (reused for all model calls)
    http_client = httpx.AsyncClient(timeout=180.0)
    app.state.http_client = http_client

    # Background extraction worker
    extraction_worker = ExtractionWorker(db=db, graph_client=graph_client)
    extraction_worker.start()
    app.state.extraction_worker = extraction_worker

    logger.info("Gateway ready — listening on %s:%s",
                os.environ.get("GATEWAY_HOST", "0.0.0.0"),
                os.environ.get("GATEWAY_PORT", "8000"))

    yield   # ── app is running ─────────────────────────────────────────────────

    logger.info("Shutting down AI Memory Gateway…")
    extraction_worker.stop()
    await graph_client.close()
    await http_client.aclose()
    logger.info("Shutdown complete")


# ── App ────────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="AI Memory Knowledge Graph Gateway",
    description="Local-first memory gateway: captures, graphs, and injects AI conversation memory.",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # localhost only in practice; tighten if exposed
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)


# ── Entrypoint ─────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run(
        "apps.gateway.main:app",
        host=os.environ.get("GATEWAY_HOST", "0.0.0.0"),
        port=int(os.environ.get("GATEWAY_PORT", 8000)),
        reload=False,
        log_level=log_level.lower(),
    )
