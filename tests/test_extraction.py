"""
tests/test_extraction.py
────────────────────────
Unit tests for:
  - apps/workers/entity_extractor._parse_json
  - apps/workers/entity_extractor.extract_from_turn  (Ollama + Gemini paths)

All tests are pure unit tests — no Ollama or Gemini required.
httpx.AsyncClient is mocked throughout.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ── Make project root importable ──────────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).parents[1]))


# =============================================================================
# _parse_json
# =============================================================================

class TestParseJson:
    """_parse_json must handle plain JSON, markdown-fenced JSON, and garbage."""

    def _parse(self, raw):
        from apps.workers.entity_extractor import _parse_json
        return _parse_json(raw)

    # ── happy paths ──────────────────────────────────────────────────────────

    def test_plain_json_object(self):
        raw = '{"entities": [], "facts": [], "episode_summary": "Test."}'
        result = self._parse(raw)
        assert result["episode_summary"] == "Test."
        assert result["entities"] == []

    def test_plain_json_with_whitespace(self):
        raw = '  \n  {"facts": [{"claim": "foo", "classification": "fact"}]}  \n'
        result = self._parse(raw)
        assert result["facts"][0]["claim"] == "foo"

    def test_markdown_fenced_json(self):
        """Some models wrap their response in ```json ... ```."""
        raw = '```json\n{"entities": [{"name": "Neo4j", "type": "Tool", "description": "graph DB"}], "facts": [], "episode_summary": "Neo4j setup."}\n```'
        result = self._parse(raw)
        assert result["entities"][0]["name"] == "Neo4j"

    def test_markdown_fenced_no_language_tag(self):
        raw = '```\n{"episode_summary": "minimal"}\n```'
        result = self._parse(raw)
        assert result["episode_summary"] == "minimal"

    def test_nested_structure(self):
        payload = {
            "entities": [
                {"name": "Graphiti", "type": "Tool", "description": "Memory ORM"},
                {"name": "Ramakrishna", "type": "Person", "description": "Developer"},
            ],
            "facts": [
                {"claim": "Graphiti wraps Neo4j", "classification": "fact"},
                {"claim": "User prefers dark mode", "classification": "preference"},
            ],
            "episode_summary": "Discussion about memory architecture.",
        }
        raw = json.dumps(payload)
        result = self._parse(raw)
        assert len(result["entities"]) == 2
        assert result["facts"][1]["classification"] == "preference"

    # ── failure paths ────────────────────────────────────────────────────────

    def test_invalid_json_returns_empty_dict(self):
        result = self._parse("This is not JSON at all")
        assert result == {}

    def test_empty_string_returns_empty_dict(self):
        result = self._parse("")
        assert result == {}

    def test_partial_json_returns_empty_dict(self):
        result = self._parse('{"entities": [')
        assert result == {}

    def test_fenced_invalid_json_returns_empty_dict(self):
        result = self._parse("```json\nnot valid JSON\n```")
        assert result == {}

    def test_array_input_treated_as_valid_json(self):
        """Arrays are valid JSON — _parse_json should not crash."""
        result = self._parse("[]")
        assert result == []


# =============================================================================
# Shared mock factory
# =============================================================================

def _mock_ollama_response(payload: dict) -> MagicMock:
    """Build a mock httpx.Response that mimics Ollama /api/generate."""
    mock = MagicMock()
    mock.raise_for_status = MagicMock()
    mock.json.return_value = {"response": json.dumps(payload)}
    return mock


def _mock_gemini_response(payload: dict) -> MagicMock:
    """Build a mock httpx.Response that mimics Gemini generateContent."""
    mock = MagicMock()
    mock.raise_for_status = MagicMock()
    mock.json.return_value = {
        "candidates": [
            {"content": {"parts": [{"text": json.dumps(payload)}]}}
        ]
    }
    return mock


def _make_async_client(response: MagicMock) -> AsyncMock:
    client = AsyncMock()
    client.post = AsyncMock(return_value=response)
    return client


# =============================================================================
# extract_from_turn — Ollama path
# =============================================================================

class TestExtractFromTurnOllama:
    """extract_from_turn with Ollama as the extraction backend."""

    _GOOD_PAYLOAD = {
        "entities": [
            {"name": "Neo4j", "type": "Tool", "description": "Graph database"},
            {"name": "Graphiti", "type": "Tool", "description": "Memory ORM"},
        ],
        "facts": [
            {"claim": "Neo4j stores the knowledge graph", "classification": "fact"},
            {"claim": "User prefers local models", "classification": "preference"},
        ],
        "episode_summary": "Discussion about the memory architecture using Neo4j and Graphiti.",
    }

    @pytest.mark.asyncio
    async def test_returns_extraction_result(self):
        from apps.workers.entity_extractor import extract_from_turn
        from schemas.graph import ExtractionResult

        client = _make_async_client(_mock_ollama_response(self._GOOD_PAYLOAD))
        with patch.dict("os.environ", {}, clear=False):
            # Ensure GEMINI_API_KEY is not set
            import os
            os.environ.pop("GEMINI_API_KEY", None)
            result = await extract_from_turn("evt-001", "How does Neo4j work?", "It stores graphs.", "global:work", client)

        assert isinstance(result, ExtractionResult)
        assert result.event_id == "evt-001"
        assert result.group_id == "global:work"

    @pytest.mark.asyncio
    async def test_entities_parsed_correctly(self):
        from apps.workers.entity_extractor import extract_from_turn
        from schemas.graph import NodeType

        client = _make_async_client(_mock_ollama_response(self._GOOD_PAYLOAD))
        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-002", "p", "r", "global:work", client)

        names = {e.name for e in result.entities}
        assert "Neo4j" in names
        assert "Graphiti" in names

    @pytest.mark.asyncio
    async def test_facts_parsed_correctly(self):
        from apps.workers.entity_extractor import extract_from_turn
        from schemas.graph import MemoryClassification

        client = _make_async_client(_mock_ollama_response(self._GOOD_PAYLOAD))
        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-003", "p", "r", "global:work", client)

        claims = {f.claim for f in result.facts}
        assert "Neo4j stores the knowledge graph" in claims
        assert "User prefers local models" in claims

        pref_facts = [f for f in result.facts if f.classification == MemoryClassification.PREFERENCE]
        assert len(pref_facts) == 1

    @pytest.mark.asyncio
    async def test_episode_summary_captured(self):
        from apps.workers.entity_extractor import extract_from_turn

        client = _make_async_client(_mock_ollama_response(self._GOOD_PAYLOAD))
        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-004", "p", "r", "global:work", client)

        assert result.episode_summary is not None
        assert "Neo4j" in result.episode_summary

    @pytest.mark.asyncio
    async def test_node_type_mapping_project(self):
        payload = {
            "entities": [{"name": "aimkgg", "type": "Project", "description": "Memory gateway"}],
            "facts": [],
            "episode_summary": "Working on aimkgg.",
        }
        from apps.workers.entity_extractor import extract_from_turn
        from schemas.graph import NodeType

        client = _make_async_client(_mock_ollama_response(payload))
        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-005", "p", "r", "global:work", client)

        assert result.entities[0].entity_type == NodeType.PROJECT

    @pytest.mark.asyncio
    async def test_node_type_mapping_file(self):
        payload = {
            "entities": [{"name": "router.py", "type": "File", "description": "FastAPI router"}],
            "facts": [],
            "episode_summary": "Editing router.py.",
        }
        from apps.workers.entity_extractor import extract_from_turn
        from schemas.graph import NodeType

        client = _make_async_client(_mock_ollama_response(payload))
        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-006", "p", "r", "global:work", client)

        assert result.entities[0].entity_type == NodeType.FILE

    @pytest.mark.asyncio
    async def test_unknown_entity_type_defaults_to_entity(self):
        payload = {
            "entities": [{"name": "Mystery", "type": "Widget", "description": "unknown type"}],
            "facts": [],
            "episode_summary": "Testing unknown types.",
        }
        from apps.workers.entity_extractor import extract_from_turn
        from schemas.graph import NodeType

        client = _make_async_client(_mock_ollama_response(payload))
        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-007", "p", "r", "global:work", client)

        assert result.entities[0].entity_type == NodeType.ENTITY

    @pytest.mark.asyncio
    async def test_unknown_classification_defaults_to_fact(self):
        payload = {
            "entities": [],
            "facts": [{"claim": "some claim", "classification": "banana"}],
            "episode_summary": "Test.",
        }
        from apps.workers.entity_extractor import extract_from_turn
        from schemas.graph import MemoryClassification

        client = _make_async_client(_mock_ollama_response(payload))
        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-008", "p", "r", "global:work", client)

        assert result.facts[0].classification == MemoryClassification.FACT

    @pytest.mark.asyncio
    async def test_empty_payload_returns_empty_result(self):
        payload = {"entities": [], "facts": [], "episode_summary": ""}
        from apps.workers.entity_extractor import extract_from_turn

        client = _make_async_client(_mock_ollama_response(payload))
        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-009", "p", "r", "global:work", client)

        assert result.entities == []
        assert result.facts == []

    @pytest.mark.asyncio
    async def test_llm_failure_returns_empty_result(self):
        """If the LLM call raises, extract_from_turn returns an empty ExtractionResult."""
        import httpx as _httpx
        from apps.workers.entity_extractor import extract_from_turn

        client = AsyncMock()
        client.post = AsyncMock(side_effect=_httpx.ConnectError("refused"))

        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-010", "p", "r", "global:work", client)

        assert result.event_id == "evt-010"
        assert result.entities == []
        assert result.facts == []

    @pytest.mark.asyncio
    async def test_malformed_json_response_returns_empty_result(self):
        """Ollama returns garbage text — should degrade gracefully."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"response": "I cannot extract anything useful here."}

        from apps.workers.entity_extractor import extract_from_turn

        client = _make_async_client(mock_resp)
        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-011", "p", "r", "global:work", client)

        assert result.entities == []
        assert result.facts == []

    @pytest.mark.asyncio
    async def test_source_event_id_set_on_entities_and_facts(self):
        payload = {
            "entities": [{"name": "Ollama", "type": "Tool", "description": "Local LLM runner"}],
            "facts": [{"claim": "Ollama runs locally", "classification": "fact"}],
            "episode_summary": "About Ollama.",
        }
        from apps.workers.entity_extractor import extract_from_turn

        client = _make_async_client(_mock_ollama_response(payload))
        import os; os.environ.pop("GEMINI_API_KEY", None)
        result = await extract_from_turn("evt-012", "p", "r", "global:work", client)

        assert result.entities[0].source_event_id == "evt-012"
        assert result.facts[0].source_event_id == "evt-012"


# =============================================================================
# extract_from_turn — Gemini path
# =============================================================================

class TestExtractFromTurnGemini:
    """extract_from_turn uses Gemini when GEMINI_API_KEY is set."""

    _PAYLOAD = {
        "entities": [{"name": "Gemini", "type": "Tool", "description": "Google AI model"}],
        "facts": [{"claim": "Gemini is used for extraction", "classification": "fact"}],
        "episode_summary": "Using Gemini for memory extraction.",
    }

    @pytest.mark.asyncio
    async def test_gemini_path_called_when_key_set(self):
        from apps.workers.entity_extractor import extract_from_turn

        client = _make_async_client(_mock_gemini_response(self._PAYLOAD))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-key-123"}):
            result = await extract_from_turn("evt-g01", "p", "r", "global:work", client)

        assert result.event_id == "evt-g01"
        # Gemini path was called — verify the POST went to the right URL
        call_args = client.post.call_args
        assert "generativelanguage.googleapis.com" in call_args[0][0]

    @pytest.mark.asyncio
    async def test_gemini_entities_parsed(self):
        from apps.workers.entity_extractor import extract_from_turn

        client = _make_async_client(_mock_gemini_response(self._PAYLOAD))
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-key-123"}):
            result = await extract_from_turn("evt-g02", "p", "r", "global:work", client)

        assert any(e.name == "Gemini" for e in result.entities)

    @pytest.mark.asyncio
    async def test_gemini_failure_returns_empty_result(self):
        import httpx as _httpx
        from apps.workers.entity_extractor import extract_from_turn

        client = AsyncMock()
        client.post = AsyncMock(side_effect=_httpx.TimeoutException("timeout"))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-key-123"}):
            result = await extract_from_turn("evt-g03", "p", "r", "global:work", client)

        assert result.entities == []
        assert result.facts == []


# =============================================================================
# extract_from_turn — scope stored on result
# =============================================================================

class TestExtractFromTurnScope:
    @pytest.mark.asyncio
    async def test_group_id_matches_scope(self):
        payload = {"entities": [], "facts": [], "episode_summary": "test"}
        from apps.workers.entity_extractor import extract_from_turn
        import os; os.environ.pop("GEMINI_API_KEY", None)

        for scope in ("project:aimkgg", "global:personal", "app:cowork"):
            client = _make_async_client(_mock_ollama_response(payload))
            result = await extract_from_turn("evt-s01", "p", "r", scope, client)
            assert result.group_id == scope, f"Expected {scope}, got {result.group_id}"
