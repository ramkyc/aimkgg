"""
Basic smoke tests for the gateway API.
Run with: pytest tests/test_gateway.py -v

Requires the gateway to NOT be running (tests use TestClient / mocked dependencies).
"""

from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient

# We import app lazily inside tests to allow mocking before import


@pytest.fixture
def mock_app():
    """Create a test app with mocked state."""
    with (
        patch("apps.retriever.graph_client.GraphClient") as MockGraph,
        patch("data.db.TranscriptStore") as MockDB,
        patch("apps.retriever.transcript_search.TranscriptSearch") as MockSearch,
        patch("apps.workers.extraction_worker.ExtractionWorker") as MockWorker,
    ):
        mock_graph = MockGraph.return_value
        mock_graph.connect = AsyncMock()
        mock_graph.close = AsyncMock()   # fix: close() is awaited in lifespan shutdown
        mock_graph.search_facts = AsyncMock(return_value=[])
        mock_graph.search_nodes = AsyncMock(return_value=[])
        mock_graph.get_episodes = AsyncMock(return_value=[])
        mock_graph._graphiti = MagicMock()

        mock_db = MockDB.return_value
        mock_db.initialise = AsyncMock()
        mock_db.save_event = AsyncMock()
        mock_db.health_check = AsyncMock(return_value=True)

        mock_search = MockSearch.return_value
        mock_search.search = AsyncMock(return_value=[])

        mock_worker = MockWorker.return_value
        mock_worker.start = MagicMock()
        mock_worker.stop = MagicMock()

        from apps.gateway.main import app
        app.state.graph_client = mock_graph
        app.state.db = mock_db
        app.state.transcript_search = mock_search
        app.state.extraction_worker = mock_worker

        yield app


def test_health_endpoint(mock_app):
    with TestClient(mock_app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert "status" in data
        assert "graph" in data
        assert "db" in data


def test_retrieve_endpoint_no_memory(mock_app):
    with TestClient(mock_app) as client:
        resp = client.post("/retrieve", json={
            "prompt": "What is the retrieval pipeline?",
            "scope": "global:work",
            "app_id": "test",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert "context_block" in data
        assert "memory_context_used" in data


def test_ingest_endpoint(mock_app):
    with TestClient(mock_app) as client:
        resp = client.post("/ingest", json={
            "source_app": "test",
            "scope": "global:work",
            "events": [{
                "prompt": "What is the capital of France?",
                "response": "Paris.",
                "session_id": "test-session-001",
            }]
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["accepted"] == 1
        assert len(data["event_ids"]) == 1
