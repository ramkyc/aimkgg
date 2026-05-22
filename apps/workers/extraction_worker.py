"""
extraction_worker.py
────────────────────
Background worker that drains the SQLite extraction queue.

Runs in a persistent asyncio task. Every EXTRACTION_INTERVAL_SECONDS it:
  1. Fetches a batch of unextracted events from SQLite
  2. Calls entity_extractor to get structured output from a local LLM
  3. Writes the episode + entities to Graphiti via graph_client.add_episode
  4. Marks events as extracted in SQLite

The worker is deliberately lightweight for Phase 1. It can be upgraded to a
Celery/Redis queue in later phases for concurrency and retry management.
"""

from __future__ import annotations

import asyncio
import logging
import os

import httpx

from apps.workers.entity_extractor import extract_from_turn
from apps.retriever.graph_client import GraphClient

logger = logging.getLogger(__name__)

_INTERVAL = int(os.environ.get("EXTRACTION_INTERVAL_SECONDS", 30))
_BATCH_SIZE = int(os.environ.get("EXTRACTION_BATCH_SIZE", 5))


class ExtractionWorker:
    def __init__(self, db, graph_client: GraphClient) -> None:
        self._db = db
        self._graph = graph_client
        self._task: asyncio.Task | None = None
        self._running = False
        self._http_client: httpx.AsyncClient | None = None

    def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="extraction-worker")
        logger.info("ExtractionWorker started (interval=%ds, batch=%d)", _INTERVAL, _BATCH_SIZE)

    def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        self._http_client = httpx.AsyncClient(timeout=90.0)
        try:
            while self._running:
                try:
                    await self._process_batch()
                except Exception as exc:
                    logger.error("ExtractionWorker batch error: %s", exc, exc_info=True)
                await asyncio.sleep(_INTERVAL)
        finally:
            if self._http_client:
                await self._http_client.aclose()
            logger.info("ExtractionWorker stopped")

    async def _process_batch(self) -> None:
        events = await self._db.get_unextracted(limit=_BATCH_SIZE)
        if not events:
            return

        logger.info("Extracting %d event(s) from queue", len(events))

        for event in events:
            try:
                result = await extract_from_turn(
                    event_id=event.event_id,
                    prompt=event.prompt,
                    response=event.response,
                    scope=event.scope or "global:work",
                    http_client=self._http_client,
                )

                # Build episode content for Graphiti
                episode_content = self._build_episode_content(event, result)
                episode_name = f"Turn from {event.app_id or 'unknown'} [{event.event_id[:8]}]"

                await self._graph.add_episode(
                    name=episode_name,
                    content=episode_content,
                    group_id=result.group_id or event.scope or "global:work",
                    source_description=event.app_id or "ai-memory-gateway",
                )

                await self._db.mark_extracted(event.event_id)
                logger.debug("Extracted event %s → %d entities, %d facts",
                             event.event_id[:8], len(result.entities), len(result.facts))

            except Exception as exc:
                logger.error("Failed to extract event %s: %s", event.event_id[:8], exc)
                # Don't mark as extracted — will retry next batch

    def _build_episode_content(self, event, result) -> str:
        """
        Compose the text that goes into Graphiti as the episode body.
        Graphiti's LLM will further decompose this into nodes and edges,
        so we include the summary plus the raw turn for maximum signal.
        """
        parts: list[str] = []

        if result.episode_summary:
            parts.append(f"Summary: {result.episode_summary}")

        if result.facts:
            facts_text = " | ".join(f.claim for f in result.facts[:10])
            parts.append(f"Key facts: {facts_text}")

        if result.entities:
            entities_text = ", ".join(
                f"{e.name} ({e.entity_type.value})" for e in result.entities[:8]
            )
            parts.append(f"Entities mentioned: {entities_text}")

        # Include truncated raw turn for Graphiti's own extraction pass
        parts.append(f"\nUSER: {event.prompt[:600]}")
        parts.append(f"ASSISTANT: {event.response[:600]}")

        return "\n".join(parts)
