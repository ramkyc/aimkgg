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
def mock_app(tmp_path, monkeypatch):
    """Create a test app with mocked state."""
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "transcripts.db"))
    import apps.gateway.main as main

    # Patch the names the app actually looks up: patching the source modules has
    # no effect once apps.gateway.main has been imported.
    with (
        patch.object(main, "GraphClient") as MockGraph,
        patch.object(main, "TranscriptStore") as MockDB,
        patch.object(main, "TranscriptSearch") as MockSearch,
        patch.object(main, "ExtractionWorker") as MockWorker,
        patch("apps.gateway.router.summarize_turn", AsyncMock(return_value="summary")),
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
        mock_db.content_hash_exists = AsyncMock(return_value=False)
        mock_db.health_check = AsyncMock(return_value=True)

        mock_search = MockSearch.return_value
        mock_search.search = AsyncMock(return_value=[])

        mock_worker = MockWorker.return_value
        mock_worker.start = MagicMock()
        mock_worker.stop = MagicMock()

        yield main.app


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
        saved = mock_app.state.db.save_event.await_args.args[0]
        assert saved.event_summary == "summary"
