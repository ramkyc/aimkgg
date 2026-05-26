"""
graph_client.py
───────────────
Thin async wrapper around Graphiti. Provides the four core operations used
by the retriever (search_facts, search_nodes, get_episodes) and the one
write operation used by the extraction worker (add_episode).

All Graphiti calls are retried with exponential back-off to handle transient
Neo4j connectivity hiccups at startup.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

logger = logging.getLogger(__name__)


def _sanitize_group_id(group_id: str) -> str:
    """
    Graphiti group_ids must be alphanumeric + dashes + underscores only.
    Our scopes use 'project:name' / 'global:work' — replace ':' with '-'.
    """
    return group_id.replace(":", "-").replace("/", "-").replace(".", "-")

# Graphiti is imported lazily so the rest of the app can be imported even if
# graphiti-core is not yet installed (useful during early bootstrapping).
try:
    from graphiti_core import Graphiti
    from graphiti_core.nodes import EpisodeType
    from graphiti_core.llm_client import LLMConfig
    from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient
    from graphiti_core.embedder import OpenAIEmbedder, OpenAIEmbedderConfig
    _GRAPHITI_AVAILABLE = True
except Exception as _import_err:
    _GRAPHITI_AVAILABLE = False
    logger.warning("graphiti-core import failed — graph operations will be no-ops. Reason: %s", _import_err)


def _require_graphiti() -> None:
    if not _GRAPHITI_AVAILABLE:
        raise RuntimeError(
            "graphiti-core is not installed. Run: pip install graphiti-core"
        )


class GraphClient:
    """
    Async client for Graphiti + Neo4j.
    Create one instance at app startup and share it across requests.
    """

    def __init__(
        self,
        neo4j_uri: str | None = None,
        neo4j_user: str | None = None,
        neo4j_password: str | None = None,
        llm_client: Any | None = None,
        embedder: Any | None = None,
    ) -> None:
        if not _GRAPHITI_AVAILABLE:
            logger.warning("GraphClient created in no-op mode — graphiti-core unavailable")
            self._graphiti = None
            return
        self._uri = neo4j_uri or os.environ["NEO4J_URI"]
        self._user = neo4j_user or os.environ["NEO4J_USER"]
        self._password = neo4j_password or os.environ["NEO4J_PASSWORD"]
        ollama_base = os.environ.get("OLLAMA_REAL_HOST", "http://localhost:11434")
        ollama_v1 = ollama_base.rstrip("/") + "/v1"

        # Use Gemini API if key is present, otherwise fall back to local Ollama.
        gemini_key = os.environ.get("GEMINI_API_KEY")
        if gemini_key:
            logger.info("Initializing Graphiti LLM client with cloud-based Gemini (gemini-2.0-flash) natively")
            from graphiti_core.llm_client.gemini_client import GeminiClient
            self._llm_client = llm_client or GeminiClient(
                config=LLMConfig(
                    api_key=gemini_key,
                    model="gemini-2.0-flash",
                )
            )
        else:
            self._llm_client = llm_client or OpenAIGenericClient(
                config=LLMConfig(
                    api_key="ollama",          # Ollama ignores the key but the field is required
                    model=os.environ.get("EXTRACTION_MODEL", "mistral:7b"),
                    base_url=ollama_v1,
                )
            )
        self._embedder = embedder or OpenAIEmbedder(
            config=OpenAIEmbedderConfig(
                api_key="ollama",
                embedding_model=os.environ.get("EMBEDDING_MODEL", "nomic-embed-text"),
                base_url=ollama_v1,
            )
        )
        self._graphiti: Graphiti | None = None

    async def connect(self) -> None:
        """Initialise the Graphiti client and verify Neo4j connectivity."""
        _require_graphiti()
        self._graphiti = Graphiti(
            uri=self._uri,
            user=self._user,
            password=self._password,
            llm_client=self._llm_client,
            embedder=self._embedder,
        )
        await self._graphiti.build_indices_and_constraints()
        logger.info("GraphClient connected to Neo4j at %s", self._uri)

    async def close(self) -> None:
        if self._graphiti:
            await self._graphiti.close()
            logger.info("GraphClient disconnected")

    # ── Write ──────────────────────────────────────────────────────────────────

    async def add_episode(
        self,
        name: str,
        content: str,
        group_id: str,
        source_description: str = "conversation",
        episode_type: str = "message",
    ) -> str | None:
        """
        Ingest a conversation turn or summary as a new episode.
        Returns the episode UUID assigned by Graphiti.
        """
        if not self._graphiti:
            logger.warning("GraphClient not connected — skipping add_episode")
            return None
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(3),
                wait=wait_exponential(multiplier=1, min=1, max=8),
                # Only retry on transient errors — TypeError/AttributeError are code
                # bugs and should surface immediately, not be swallowed after 3 retries.
                retry=retry_if_exception_type((IOError, OSError, ConnectionError)),
            ):
                with attempt:
                    result = await self._graphiti.add_episode(
                        name=name,
                        episode_body=content,
                        group_id=_sanitize_group_id(group_id),
                        source=EpisodeType.message,
                        source_description=source_description,
                        reference_time=datetime.now(timezone.utc),
                    )
                    if result is None:
                        return None
                    # AddEpisodeResults wraps the episode; try common attribute names
                    ep = getattr(result, "episode", result)
                    return str(getattr(ep, "uuid", getattr(ep, "id", id(ep))))
        except RetryError as exc:
            # Unwrap the actual cause so we see the real error, not "RetryError[...]"
            real_exc = exc.last_attempt.exception()
            logger.error(
                "add_episode failed after retries. Underlying error: %s: %s",
                type(real_exc).__name__,
                real_exc,
                exc_info=real_exc,
            )
            return None
        except Exception as exc:
            logger.error(
                "add_episode failed: %s: %s",
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            return None

    # ── Read ───────────────────────────────────────────────────────────────────

    async def search_facts(
        self,
        query: str,
        group_ids: list[str],
        limit: int = 8,
    ) -> list[dict]:
        """Return a list of fact dicts relevant to the query within the given namespaces."""
        if not self._graphiti:
            return []
        try:
            results = await self._graphiti.search(
                query=query,
                group_ids=[_sanitize_group_id(g) for g in group_ids],
                num_results=limit,
            )
            # Graphiti returns Edge objects; normalise to dicts
            out = []
            for r in (results or []):
                valid_at = getattr(r, "valid_at", None)
                out.append({
                    "fact_id": str(getattr(r, "uuid", "")),
                    "claim": getattr(r, "fact", getattr(r, "name", str(r))),
                    "group_id": getattr(r, "group_id", ""),
                    "valid_at": valid_at.isoformat() if hasattr(valid_at, "isoformat") else (str(valid_at) if valid_at else None),
                    "confidence": float(getattr(r, "confidence", 1.0)),
                })
            return out
        except Exception as exc:
            logger.error("search_facts failed: %s", exc)
            return []

    async def search_nodes(
        self,
        query: str,
        group_ids: list[str],
        limit: int = 6,
    ) -> list[dict]:
        """Return entity/node dicts relevant to the query.

        Uses search_() with NodeSearchConfig so we get actual EntityNode
        objects (people, tools, concepts) rather than EntityEdge objects
        (relationship types like HAS_COMMENTARY) which graphiti.search()
        returns by default.
        """
        if not self._graphiti:
            return []
        try:
            from graphiti_core.search.search_config import (
                NodeSearchConfig,
                NodeSearchMethod,
                NodeReranker,
                SearchConfig,
            )
            config = SearchConfig(
                node_config=NodeSearchConfig(
                    search_methods=[
                        NodeSearchMethod.cosine_similarity,
                        NodeSearchMethod.bm25,
                    ],
                    reranker=NodeReranker.rrf,
                ),
                limit=limit,
            )
            results = await self._graphiti.search_(
                query=query,
                config=config,
                group_ids=[_sanitize_group_id(g) for g in group_ids],
            )
            nodes = results.nodes or []
            return [
                {
                    "node_id": str(getattr(n, "uuid", "")),
                    "node_type": getattr(n, "node_type", type(n).__name__) or "Entity",
                    "name": getattr(n, "name", str(n)),
                    "summary": getattr(n, "summary", None),
                    "group_id": getattr(n, "group_id", ""),
                    "confidence": float(getattr(n, "confidence", 1.0)),
                }
                for n in nodes
            ]
        except Exception as exc:
            logger.error("search_nodes failed: %s", exc)
            return []

    async def get_episodes(
        self,
        group_id: str,
        last_n: int = 5,
        query: str | None = None,
    ) -> list[dict]:
        """
        Return up to last_n episodes from the given namespace.

        When *query* is provided, episodes are ranked by BM25 relevance to the
        query text (using Graphiti's search_() API with EpisodeSearchConfig).
        When no query is given, falls back to plain recency ordering.
        """
        if not self._graphiti:
            return []

        # ── Relevance path ─────────────────────────────────────────────────────
        if query:
            try:
                from graphiti_core.search.search_config import (
                    EpisodeSearchConfig,
                    EpisodeSearchMethod,
                    EpisodeReranker,
                    SearchConfig,
                )
                config = SearchConfig(
                    episode_config=EpisodeSearchConfig(
                        search_methods=[EpisodeSearchMethod.bm25],
                        reranker=EpisodeReranker.rrf,
                    ),
                    limit=last_n,
                )
                results = await self._graphiti.search_(
                    query=query,
                    config=config,
                    group_ids=[_sanitize_group_id(group_id)],
                )
                episodes = results.episodes or []
                if episodes:
                    return [
                        {
                            "episode_id": str(getattr(ep, "uuid", "")),
                            "summary": getattr(ep, "content", getattr(ep, "summary", str(ep))),
                            "group_id": group_id,
                            "timestamp": str(getattr(ep, "valid_at", getattr(ep, "created_at", ""))),
                        }
                        for ep in episodes
                    ]
                # If BM25 returned nothing, fall through to recency fallback below
                logger.debug("BM25 episode search returned 0 results for query — falling back to recency")
            except Exception as exc:
                logger.warning("get_episodes (relevance path) failed, falling back to recency: %s", exc)

        # ── Recency fallback (no query, or BM25 returned nothing) ──────────────
        try:
            episodes = await self._graphiti.retrieve_episodes(
                reference_time=datetime.now(timezone.utc),
                last_n=last_n,
                group_ids=[_sanitize_group_id(group_id)],
            )
            return [
                {
                    "episode_id": str(getattr(ep, "uuid", "")),
                    "summary": getattr(ep, "content", getattr(ep, "summary", str(ep))),
                    "group_id": group_id,
                    "timestamp": str(getattr(ep, "valid_at", getattr(ep, "created_at", ""))),
                }
                for ep in (episodes or [])
            ]
        except Exception as exc:
            logger.error("get_episodes failed: %s", exc)
            return []
