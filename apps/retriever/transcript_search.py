"""
transcript_search.py
────────────────────
Embedding-based semantic search over the SQLite transcript store.
Returns raw text snippets from past prompts/responses that are semantically
close to the current query.

Uses the local Ollama embedding endpoint (nomic-embed-text) — no extra Python
dependencies beyond httpx (already a project requirement).

Configuration (via .env):
  EMBEDDING_BASE_URL   Ollama base URL          (default: http://localhost:11434)
  EMBEDDING_MODEL      Ollama embedding model   (default: nomic-embed-text)
  SQLITE_PATH          SQLite transcript DB     (default: data/sqlite/transcripts.db)
"""

from __future__ import annotations

from collections import OrderedDict
import logging
import math
import os
import sqlite3

import httpx

logger = logging.getLogger(__name__)

# ── Config ─────────────────────────────────────────────────────────────────────
_OLLAMA_BASE = os.environ.get("EMBEDDING_BASE_URL", "http://localhost:11434").rstrip("/")
_EMBED_MODEL = os.environ.get("EMBEDDING_MODEL", "nomic-embed-text")
_EMBED_URL = f"{_OLLAMA_BASE}/api/embed"

# Cap corpus size: nomic-embed-text is fast, but 500 API calls would stall retrieval
_CORPUS_LIMIT = 200

# Batch size and LRU cache capacity for corpus embeddings (read at call time)
_EMBED_BATCH_SIZE = 16
_EMBED_CACHE_MAX = 2000

# Minimum cosine similarity to include a snippet
_MIN_SCORE = 0.30


# ── Pure-Python cosine similarity (no numpy) ───────────────────────────────────

def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


# ── Ollama embed helper ────────────────────────────────────────────────────────

async def _embed_batch(texts: list[str], client: httpx.AsyncClient) -> list[list[float]] | None:
    """
    Embed a list of texts via Ollama /api/embed (batch endpoint).
    Returns a list of embedding vectors, or None if Ollama is unreachable.
    """
    try:
        resp = await client.post(
            _EMBED_URL,
            json={"model": _EMBED_MODEL, "input": texts},
            timeout=60.0,
        )
        resp.raise_for_status()
        return resp.json()["embeddings"]
    except httpx.HTTPStatusError as exc:
        logger.error("Ollama embed HTTP error %s: %s", exc.response.status_code, exc)
    except httpx.ConnectError:
        logger.warning("Ollama not reachable at %s — transcript search will fall back to LIKE", _OLLAMA_BASE)
    except Exception as exc:
        logger.error("Ollama embed failed: %s", exc)
    return None


# ── Main class ─────────────────────────────────────────────────────────────────

class TranscriptSearch:
    """
    Semantic search over the SQLite transcript store using Ollama embeddings.

    Corpus text embeddings are cached per instance in an in-memory LRU cache
    (up to _EMBED_CACHE_MAX entries) so each unique text is embedded once;
    the query is embedded on every call. Falls back to a simple SQL LIKE
    search when Ollama is unavailable.
    """

    def __init__(self, db_path: str | None = None) -> None:
        self._db_path = db_path or os.environ.get("SQLITE_PATH", "data/sqlite/transcripts.db")
        self._embed_cache: OrderedDict[str, list[float]] = OrderedDict()

    def _cache_get(self, text: str) -> list[float] | None:
        """Return cached embedding for `text` and mark it recently used."""
        vec = self._embed_cache.get(text)
        if vec is not None:
            self._embed_cache.move_to_end(text)
        return vec

    def _cache_put(self, text: str, vec: list[float]) -> None:
        """Store embedding for `text`, evicting least recently used entries if over capacity."""
        max_entries = _EMBED_CACHE_MAX
        if max_entries <= 0:
            self._embed_cache.clear()
            return
        self._embed_cache[text] = vec
        self._embed_cache.move_to_end(text)
        while len(self._embed_cache) > max_entries:
            self._embed_cache.popitem(last=False)

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    async def search(
        self,
        query: str,
        scope: str | None = None,
        limit: int = 4,
    ) -> list[str]:
        """
        Return up to `limit` text snippets semantically similar to `query`.
        Falls back to SQL LIKE search when Ollama is unreachable.
        """
        try:
            return await self._embedding_search(query, scope, limit)
        except Exception as exc:
            logger.error("Embedding search failed, falling back to LIKE search: %s", exc)
            return self._fallback_search(query, scope, limit)

    async def _embedding_search(
        self, query: str, scope: str | None, limit: int
    ) -> list[str]:
        # ── 1. Load corpus from SQLite ─────────────────────────────────────────
        # Exclude retrieve-only events: they contain the probe/MCP query text
        # itself, which causes the snippet search to return the query as its
        # own top result (feedback loop).
        # Prefer event_summary when available — it captures both question and
        # answer in a compact form. Fall back to raw response text (not the full
        # prompt+response concat, which biases toward the question half).
        conn = self._get_connection()
        try:
            sql = (
                "SELECT event_id, response, event_summary FROM events "
                "WHERE (request_type IS NULL OR request_type != 'retrieve')"
            )
            params: list = []
            if scope:
                sql += " AND scope = ?"
                params.append(scope)
            sql += f" ORDER BY timestamp DESC LIMIT {_CORPUS_LIMIT}"
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()

        if not rows:
            return []

        # Use summary when present; otherwise fall back to raw response text
        texts = [r['event_summary'] or r['response'] for r in rows]

        # Collect cached vectors for this search and deduplicate missing texts in corpus order
        vectors: dict[str, list[float]] = {}
        missing: list[str] = []
        seen_missing: set[str] = set()
        for text in texts:
            if text in vectors:
                continue
            cached = self._cache_get(text)
            if cached is not None:
                vectors[text] = cached
            elif text not in seen_missing:
                seen_missing.add(text)
                missing.append(text)

        # ── 2. Embed query + missing corpus texts in bounded batches ───────────
        batch_size = max(1, _EMBED_BATCH_SIZE)
        async with httpx.AsyncClient() as client:
            query_embeddings = await _embed_batch([query], client)
            if not query_embeddings:
                return self._fallback_search(query, scope, limit)

            for start in range(0, len(missing), batch_size):
                batch = missing[start : start + batch_size]
                batch_embeddings = await _embed_batch(batch, client)
                if batch_embeddings is None or len(batch_embeddings) != len(batch):
                    return self._fallback_search(query, scope, limit)
                for text, vec in zip(batch, batch_embeddings):
                    vectors[text] = vec
                    self._cache_put(text, vec)

        query_vec = query_embeddings[0]

        # ── 3. Cosine similarity + rank ────────────────────────────────────────
        scored: list[tuple[float, str]] = []
        for text in texts:
            score = _cosine(query_vec, vectors[text])
            if score >= _MIN_SCORE:
                scored.append((score, text))

        scored.sort(key=lambda t: t[0], reverse=True)

        # Summaries are already compact — no truncation needed
        return [text for _, text in scored[:limit]]

    def _fallback_search(self, query: str, scope: str | None, limit: int) -> list[str]:
        """Simple LIKE search used when Ollama is unavailable."""
        keywords = [w for w in query.split() if len(w) > 2][:5]
        try:
            conn = self._get_connection()
            try:
                base = "(request_type IS NULL OR request_type != 'retrieve')"
                scope_clause = " AND scope = ?" if scope else ""
                scope_params: list = [scope] if scope else []

                if not keywords:
                    # Generic query (e.g. "what do you know") — return most recent rows
                    sql = (
                        f"SELECT prompt, response, event_summary FROM events "
                        f"WHERE {base}{scope_clause} "
                        f"ORDER BY timestamp DESC LIMIT {limit}"
                    )
                    rows = conn.execute(sql, scope_params).fetchall()
                else:
                    # Search prompt, response, and event_summary for keyword matches
                    conditions = " OR ".join(
                        ["prompt LIKE ? OR response LIKE ? OR event_summary LIKE ?" for _ in keywords]
                    )
                    params: list = []
                    for kw in keywords:
                        params += [f"%{kw}%", f"%{kw}%", f"%{kw}%"]
                    full_cond = f"{base}{scope_clause} AND ({conditions})"
                    sql = (
                        f"SELECT prompt, response, event_summary FROM events "
                        f"WHERE {full_cond} ORDER BY timestamp DESC LIMIT {limit}"
                    )
                    rows = conn.execute(sql, scope_params + params).fetchall()

                results = []
                for r in rows:
                    if r['event_summary']:
                        results.append(r['event_summary'])
                    else:
                        results.append(_extract_window(r['response'], keywords))
                return results
            finally:
                conn.close()
        except Exception as exc:
            logger.error("Fallback transcript search failed: %s", exc)
            return []


def _extract_window(text: str, keywords: list[str], before: int = 150, after: int = 350) -> str:
    """
    Return a substring of `text` centred on the first keyword match.
    Falls back to the first (before+after) chars if no keyword is found.
    """
    lower = text.lower()
    best_idx = len(text)
    for kw in keywords:
        idx = lower.find(kw.lower())
        if idx != -1 and idx < best_idx:
            best_idx = idx
    if best_idx == len(text):
        # No keyword found — return the start of the text
        return text[:before + after]
    start = max(0, best_idx - before)
    end = min(len(text), best_idx + after)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return prefix + text[start:end] + suffix
