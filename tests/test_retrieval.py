"""
tests/test_retrieval.py
───────────────────────
Unit tests for:
  - apps/retriever/scope_resolver  (resolve_namespaces, resolve_project_name)
  - apps/retriever/transcript_search (_cosine, _fallback_search, embedding path)
  - apps/gateway/context_builder   (_age_decay, _filter_valid_facts, build_context_block)
"""

from __future__ import annotations

import math
import sqlite3
import tempfile
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ── Make project root importable ──────────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).parents[1]))


# =============================================================================
# scope_resolver
# =============================================================================

class TestResolveNamespaces:
    """resolve_namespaces() — namespace priority and personal-scope isolation."""

    def _resolve(self, scope, app_id="myapp", cwd=None):
        """Helper that stubs out config loading + git so tests are hermetic."""
        from apps.retriever.scope_resolver import resolve_namespaces

        fake_scope_cfg = {
            "project_scope_detection": {
                "prefer_git_root": False,
                "known_projects": {},
            }
        }
        fake_apps_cfg = {}

        with patch("apps.retriever.scope_resolver._load_config", return_value=(fake_scope_cfg, fake_apps_cfg)):
            return resolve_namespaces(scope, app_id, cwd)

    # --- happy paths ---------------------------------------------------------

    def test_global_work_always_present(self):
        ns = self._resolve("global:work")
        assert "global:work" in ns

    def test_app_scope_included(self):
        ns = self._resolve("global:work", app_id="cowork")
        assert "app:cowork" in ns

    def test_explicit_project_scope_first(self):
        ns = self._resolve("project:aimkgg", app_id="cowork")
        assert ns[0] == "project:aimkgg"

    def test_no_duplicate_namespaces(self):
        ns = self._resolve("project:aimkgg", app_id="cowork")
        assert len(ns) == len(set(ns))

    def test_priority_order_project_app_global(self):
        ns = self._resolve("project:aimkgg", app_id="cowork")
        idx = {v: i for i, v in enumerate(ns)}
        assert idx["project:aimkgg"] < idx.get("app:cowork", 999)
        assert idx.get("app:cowork", 999) < idx.get("global:work", 9999)

    # --- personal scope isolation (Task 9 bug fix) ---------------------------

    def test_personal_scope_excludes_global_work(self):
        """global:personal must NOT trigger global:work injection."""
        ns = self._resolve("global:personal", app_id="cowork")
        assert "global:work" not in ns

    def test_personal_scope_excludes_project_resolution(self):
        """global:personal must NOT fire project-scope cwd resolution."""
        ns = self._resolve("global:personal", app_id="cowork", cwd="/some/project")
        project_ns = [n for n in ns if n.startswith("project:")]
        assert project_ns == [], f"Unexpected project namespaces: {project_ns}"

    def test_personal_scope_present_when_requested(self):
        ns = self._resolve("global:personal")
        assert "global:personal" in ns

    def test_personal_prefix_also_isolated(self):
        """personal:notes should behave like global:personal — no work bleed."""
        ns = self._resolve("personal:notes", app_id="ollama")
        assert "global:work" not in ns

    def test_unknown_app_id_skipped(self):
        ns = self._resolve("global:work", app_id="unknown")
        assert "app:unknown" not in ns

    def test_empty_app_id_skipped(self):
        ns = self._resolve("global:work", app_id="")
        app_ns = [n for n in ns if n.startswith("app:")]
        assert app_ns == []


# =============================================================================
# transcript_search — _cosine
# =============================================================================

class TestCosine:
    """Pure-Python cosine similarity function."""

    def _cosine(self, a, b):
        from apps.retriever.transcript_search import _cosine
        return _cosine(a, b)

    def test_identical_vectors_returns_one(self):
        v = [1.0, 2.0, 3.0]
        assert abs(self._cosine(v, v) - 1.0) < 1e-9

    def test_orthogonal_vectors_returns_zero(self):
        a = [1.0, 0.0]
        b = [0.0, 1.0]
        assert abs(self._cosine(a, b)) < 1e-9

    def test_opposite_vectors_returns_minus_one(self):
        a = [1.0, 0.0]
        b = [-1.0, 0.0]
        assert abs(self._cosine(a, b) - (-1.0)) < 1e-9

    def test_45_degree_vectors(self):
        # [1,0] vs [1,1]/√2 — cosine = 1/√2 ≈ 0.7071
        a = [1.0, 0.0]
        b = [1.0, 1.0]
        expected = 1.0 / math.sqrt(2)
        assert abs(self._cosine(a, b) - expected) < 1e-6

    def test_zero_vector_returns_zero(self):
        assert self._cosine([0.0, 0.0], [1.0, 2.0]) == 0.0

    def test_both_zero_vectors_returns_zero(self):
        assert self._cosine([0.0], [0.0]) == 0.0

    def test_high_dimensional(self):
        n = 768
        a = [1.0] * n
        b = [1.0] * n
        assert abs(self._cosine(a, b) - 1.0) < 1e-6


# =============================================================================
# transcript_search — _fallback_search
# =============================================================================

class TestFallbackSearch:
    """_fallback_search uses SQL LIKE against an in-memory SQLite DB."""

    def _make_db(self):
        """Create a temp SQLite DB that mimics the events table."""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE events (
              event_id TEXT PRIMARY KEY,
              timestamp TEXT,
              scope TEXT,
              prompt TEXT,
              response TEXT,
              request_type TEXT,
              event_summary TEXT
            )
        """)
        conn.executemany(
            "INSERT INTO events (event_id, timestamp, scope, prompt, response) VALUES (?,?,?,?,?)",
            [
                ("e1", "2024-01-01", "global:work", "How do I configure Neo4j?", "Use bolt://localhost:7687."),
                ("e2", "2024-01-02", "global:work", "What is Graphiti used for?", "Knowledge graph ORM."),
                ("e3", "2024-01-03", "global:personal", "Remind me to buy milk", "Sure!"),
                ("e4", "2024-01-04", "global:work", "Hello", "Hi!"),
            ],
        )
        conn.commit()
        return conn

    def _make_search(self, conn):
        from apps.retriever.transcript_search import TranscriptSearch
        ts = TranscriptSearch.__new__(TranscriptSearch)
        ts._db_path = ":memory:"
        ts._get_connection = lambda: conn
        return ts

    def test_keyword_match_returns_results(self):
        conn = self._make_db()
        ts = self._make_search(conn)
        results = ts._fallback_search("configure Neo4j", scope=None, limit=5)
        # The row matches on its prompt; the snippet returned is the answer text
        assert results == ["Use bolt://localhost:7687."]

    def test_event_summary_preferred_over_response(self):
        conn = self._make_db()
        conn.execute("UPDATE events SET event_summary = 'Neo4j setup summary' WHERE event_id = 'e1'")
        ts = self._make_search(conn)
        results = ts._fallback_search("configure Neo4j", scope=None, limit=5)
        assert results == ["Neo4j setup summary"]

    def test_scope_filter_excludes_other_scopes(self):
        conn = self._make_db()
        ts = self._make_search(conn)
        # "Graphiti" is only in global:work
        results = ts._fallback_search("Graphiti", scope="global:personal", limit=5)
        assert results == []

    def test_scope_filter_includes_matching_scope(self):
        conn = self._make_db()
        ts = self._make_search(conn)
        results = ts._fallback_search("Graphiti", scope="global:work", limit=5)
        assert len(results) >= 1

    def test_short_keywords_ignored(self):
        """Words of ≤2 chars are not keywords: 'is' occurs in a row but must not match."""
        conn = self._make_db()
        ts = self._make_search(conn)
        results = ts._fallback_search("is xyzzy-no-match-term", scope=None, limit=5)
        assert results == []

    def test_three_char_keyword_matches(self):
        conn = self._make_db()
        ts = self._make_search(conn)
        assert ts._fallback_search("buy", scope=None, limit=5) == ["Sure!"]

    def test_query_without_keywords_returns_most_recent(self):
        conn = self._make_db()
        ts = self._make_search(conn)
        assert ts._fallback_search("is it", scope=None, limit=2) == ["Hi!", "Sure!"]

    def test_limit_respected(self):
        conn = self._make_db()
        ts = self._make_search(conn)
        results = ts._fallback_search("configure Graphiti graph", scope=None, limit=1)
        assert len(results) <= 1

    def test_no_match_returns_empty(self):
        conn = self._make_db()
        ts = self._make_search(conn)
        results = ts._fallback_search("xyzzy-no-match-term", scope=None, limit=5)
        assert results == []


# =============================================================================
# transcript_search — embedding path (mocked Ollama)
# =============================================================================

class TestEmbeddingSearch:
    """_embedding_search delegates to Ollama; we mock httpx.AsyncClient."""

    def _make_db_file(self):
        """Write a real temp SQLite file (aiosqlite needs a path, not :memory:)."""
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        conn = sqlite3.connect(tmp.name)
        conn.execute("""
            CREATE TABLE events (
              event_id TEXT PRIMARY KEY,
              timestamp TEXT,
              scope TEXT,
              prompt TEXT,
              response TEXT,
              request_type TEXT,
              event_summary TEXT
            )
        """)
        conn.execute(
            "INSERT INTO events (event_id, timestamp, scope, prompt, response) "
            "VALUES ('e1','2024-01-01','global:work','How to use Neo4j?','Install bolt.')"
        )
        conn.commit()
        conn.close()
        return tmp.name

    @pytest.mark.asyncio
    async def test_embedding_search_returns_ranked_results(self):
        db_path = self._make_db_file()
        try:
            from apps.retriever.transcript_search import TranscriptSearch

            ts = TranscriptSearch(db_path=db_path)

            # Mock _embed_batch: query vec and corpus vec are identical → cosine = 1.0
            vec = [0.1] * 768
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            mock_response.json.return_value = {"embeddings": [vec]}

            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)

            with patch("apps.retriever.transcript_search.httpx.AsyncClient", return_value=mock_client):
                results = await ts._embedding_search("Neo4j", "global:work", limit=4)

            assert len(results) >= 1
            assert "Neo4j" in results[0] or "bolt" in results[0]
        finally:
            os.unlink(db_path)

    @pytest.mark.asyncio
    async def test_embedding_search_falls_back_when_ollama_unavailable(self):
        db_path = self._make_db_file()
        try:
            from apps.retriever.transcript_search import TranscriptSearch
            import httpx as _httpx

            ts = TranscriptSearch(db_path=db_path)

            mock_client = AsyncMock()
            mock_client.post = AsyncMock(side_effect=_httpx.ConnectError("refused"))
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)

            with patch("apps.retriever.transcript_search.httpx.AsyncClient", return_value=mock_client):
                # search() catches and falls back; _embedding_search raises
                results = await ts.search("Neo4j", scope="global:work", limit=4)

            # Fallback LIKE search matches "Neo4j" in the prompt, returns the response
            assert results == ["Install bolt."]
        finally:
            os.unlink(db_path)


# =============================================================================
# context_builder — age decay
# =============================================================================

class TestAgeDecay:
    """_age_decay returns values in [_DECAY_FLOOR, 1.0] with cosine shape."""

    def _decay(self, valid_at):
        from apps.gateway.context_builder import _age_decay
        return _age_decay(valid_at)

    def test_none_returns_one(self):
        assert self._decay(None) == 1.0

    def test_today_returns_one(self):
        ts = datetime.now(timezone.utc).isoformat()
        assert self._decay(ts) == 1.0

    def test_very_old_returns_floor(self):
        from apps.gateway.context_builder import _DECAY_FLOOR
        old = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat()
        val = self._decay(old)
        assert val <= _DECAY_FLOOR + 0.01  # at or near floor

    def test_midpoint_between_floor_and_one(self):
        """At half the decay window the value should be roughly midway."""
        from apps.gateway.context_builder import _DECAY_DAYS, _DECAY_FLOOR
        mid = (datetime.now(timezone.utc) - timedelta(days=_DECAY_DAYS // 2)).isoformat()
        val = self._decay(mid)
        assert _DECAY_FLOOR < val < 1.0

    def test_monotone_decreasing(self):
        """Older timestamps must yield lower (or equal) decay."""
        now = datetime.now(timezone.utc)
        recent = (now - timedelta(days=10)).isoformat()
        older = (now - timedelta(days=80)).isoformat()
        assert self._decay(recent) >= self._decay(older)

    def test_invalid_timestamp_returns_one(self):
        assert self._decay("not-a-date") == 1.0


# =============================================================================
# context_builder — _filter_valid_facts
# =============================================================================

class TestFilterValidFacts:
    """_filter_valid_facts drops superseded and ephemeral facts."""

    def _make_fact(self, claim, invalid_at=None, confidence=0.9, valid_at=None):
        from schemas.graph import GraphFact
        return GraphFact(
            fact_id="f1",
            claim=claim,
            source_node_id="n1",
            target_node_id="n2",
            relation_type="has",
            group_id="global:work",
            valid_at=valid_at,
            invalid_at=invalid_at,
            confidence=confidence,
        )

    def _filter(self, facts):
        from apps.gateway.context_builder import _filter_valid_facts
        return _filter_valid_facts(facts)

    def test_valid_fact_kept(self):
        f = self._make_fact("User prefers dark mode")
        assert self._filter([f]) == [f]

    def test_superseded_fact_dropped(self):
        f = self._make_fact("Old preference", invalid_at="2024-01-01T00:00:00Z")
        assert self._filter([f]) == []

    def test_ephemeral_claim_dropped(self):
        f = self._make_fact("ephemeral greeting: hello there")
        assert self._filter([f]) == []

    def test_ephemeral_case_insensitive(self):
        f = self._make_fact("EPHEMERAL remark about the weather")
        assert self._filter([f]) == []

    def test_mixed_list_keeps_valid_only(self):
        f_valid = self._make_fact("User uses Neovim", confidence=0.95)
        f_stale = self._make_fact("User uses VS Code", invalid_at="2024-03-01T00:00:00Z")
        f_ephemeral = self._make_fact("ephemeral comment", confidence=0.5)
        result = self._filter([f_valid, f_stale, f_ephemeral])
        assert result == [f_valid]

    def test_empty_list(self):
        assert self._filter([]) == []


# =============================================================================
# context_builder — build_context_block
# =============================================================================

class TestBuildContextBlock:
    """build_context_block assembles the [MEMORY CONTEXT] block."""

    def _make_packet(self, facts=None, nodes=None, episodes=None, snippets=None):
        from schemas.graph import ContextPacket, GraphFact, GraphNode, GraphEpisode
        return ContextPacket(
            scope="global:work",
            facts=facts or [],
            nodes=nodes or [],
            episodes=episodes or [],
            snippets=snippets or [],
            retrieval_latency_ms=5,
        )

    def _make_fact(self, claim, invalid_at=None, confidence=0.9):
        from schemas.graph import GraphFact
        return GraphFact(
            fact_id="f1", claim=claim,
            source_node_id="n1", target_node_id="n2",
            relation_type="uses", group_id="global:work",
            valid_at=None, invalid_at=invalid_at, confidence=confidence,
        )

    def _make_node(self, name, summary=None, confidence=0.8):
        from schemas.graph import GraphNode, NodeType
        return GraphNode(
            node_id="nd1", node_type=NodeType.ENTITY,
            name=name, summary=summary,
            properties={}, group_id="global:work",
            created_at=None, confidence=confidence,
        )

    def _make_episode(self, summary, timestamp="2024-06-01T00:00:00Z"):
        from schemas.graph import GraphEpisode
        return GraphEpisode(
            episode_id="ep1", summary=summary,
            timestamp=timestamp, group_id="global:work",
        )

    def test_empty_packet_returns_no_memory_block(self):
        from apps.gateway.context_builder import build_context_block
        block, stats = build_context_block(self._make_packet())
        assert "No relevant memory found" in block
        assert stats.facts == 0
        assert stats.nodes == 0

    def test_fact_appears_in_block(self):
        from apps.gateway.context_builder import build_context_block
        fact = self._make_fact("User prefers Python over Ruby")
        block, stats = build_context_block(self._make_packet(facts=[fact]))
        assert "User prefers Python over Ruby" in block
        assert stats.facts == 1

    def test_superseded_fact_excluded(self):
        from apps.gateway.context_builder import build_context_block
        stale = self._make_fact("Old tool choice", invalid_at="2023-01-01T00:00:00Z")
        block, stats = build_context_block(self._make_packet(facts=[stale]))
        assert "No relevant memory found" in block
        assert stats.facts == 0

    def test_node_appears_in_block(self):
        from apps.gateway.context_builder import build_context_block
        node = self._make_node("Neo4j", summary="Graph database used for memory")
        block, stats = build_context_block(self._make_packet(nodes=[node]))
        assert "Neo4j" in block
        assert stats.nodes == 1

    def test_episode_appears_in_block(self):
        from apps.gateway.context_builder import build_context_block
        ep = self._make_episode("User set up the gateway with Ollama.")
        block, stats = build_context_block(self._make_packet(episodes=[ep]))
        assert "gateway" in block
        assert stats.episodes == 1

    def test_snippet_appears_in_block(self):
        from apps.gateway.context_builder import build_context_block
        packet = self._make_packet(snippets=["Ollama runs locally on port 11434."])
        block, stats = build_context_block(packet)
        assert "11434" in block
        assert stats.snippets == 1

    def test_budget_enforcement_truncates_excess(self):
        """When many long facts are provided, some should be cut by budget."""
        from apps.gateway.context_builder import build_context_block, _MAX_CONTEXT_TOKENS

        # Create enough long facts to exceed budget
        long_claim = "X" * 600  # ~150 tokens each
        facts = [self._make_fact(long_claim, confidence=0.9) for _ in range(50)]
        packet = self._make_packet(facts=facts)
        block, stats = build_context_block(packet)
        assert stats.facts < 50  # budget kicked in

    def test_higher_confidence_facts_ranked_first(self):
        """Higher-confidence facts should appear earlier in the block."""
        from apps.gateway.context_builder import build_context_block
        # Both must clear the MIN_FACT_CONFIDENCE cut-off to be ranked at all
        low = self._make_fact("low-conf-claim", confidence=0.5)
        high = self._make_fact("high-conf-claim", confidence=0.99)
        block, stats = build_context_block(self._make_packet(facts=[low, high]))
        assert block.index("high-conf-claim") < block.index("low-conf-claim")

    def test_below_minimum_confidence_fact_dropped(self):
        from apps.gateway.context_builder import build_context_block, _MIN_FACT_CONFIDENCE
        noise = self._make_fact("noise-claim", confidence=_MIN_FACT_CONFIDENCE - 0.01)
        block, stats = build_context_block(self._make_packet(facts=[noise]))
        assert "noise-claim" not in block
        assert stats.facts == 0

    def test_stats_counts_all_sections(self):
        from apps.gateway.context_builder import build_context_block
        packet = self._make_packet(
            facts=[self._make_fact("fact one")],
            nodes=[self._make_node("Entity A")],
            episodes=[self._make_episode("Episode summary.")],
            snippets=["A relevant snippet."],
        )
        _, stats = build_context_block(packet)
        assert stats.facts == 1
        assert stats.nodes == 1
        assert stats.episodes == 1
        assert stats.snippets == 1
