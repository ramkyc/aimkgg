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
from collections import defaultdict

import httpx

from apps.workers.entity_extractor import extract_from_turn
from apps.retriever.graph_client import GraphClient

logger = logging.getLogger(__name__)

_INTERVAL = int(os.environ.get("EXTRACTION_INTERVAL_SECONDS", 30))
_BATCH_SIZE = int(os.environ.get("EXTRACTION_BATCH_SIZE", 10))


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
                    batch_was_full = await self._process_batch()
                except Exception as exc:
                    logger.error("ExtractionWorker batch error: %s", exc, exc_info=True)
                    batch_was_full = False
                # A full batch means more backlog is likely waiting — keep draining
                # without the idle poll delay. Only back off once a batch comes back
                # short (queue is caught up), to avoid busy-looping the DB when idle.
                if not batch_was_full:
                    await asyncio.sleep(_INTERVAL)
        finally:
            if self._http_client:
                await self._http_client.aclose()
            logger.info("ExtractionWorker stopped")

    async def _process_batch(self) -> bool:
        """Process one batch. Returns True if the batch was full (backlog likely remains)."""
        events = await self._db.get_unextracted(limit=_BATCH_SIZE)
        if not events:
            return False

        logger.info("Extracting %d event(s) from queue", len(events))

        # The extraction LLM call is stateless (no graph access), so it's safe to
        # run every event in the batch concurrently.
        results = await asyncio.gather(
            *(self._extract(event) for event in events),
            return_exceptions=True,
        )

        # Graphiti requires episodes for the same group_id to be written
        # sequentially — concurrent add_episode calls on one namespace race on
        # entity resolution and can corrupt the graph. Different group_ids are
        # independent namespaces, so those groups can be written concurrently.
        groups: dict[str, list[tuple]] = defaultdict(list)
        for event, result in zip(events, results):
            if isinstance(result, Exception):
                logger.error("Failed to extract event %s: %s", event.event_id[:8], result)
                continue
            group_id = result.group_id or event.scope or "global:work"
            groups[group_id].append((event, result))

        await asyncio.gather(
            *(self._write_group(group_id, items) for group_id, items in groups.items())
        )

        return len(events) == _BATCH_SIZE

    async def _extract(self, event):
        return await extract_from_turn(
            event_id=event.event_id,
            prompt=event.prompt,
            response=event.response,
            scope=event.scope or "global:work",
            http_client=self._http_client,
        )

    async def _write_group(self, group_id: str, items: list[tuple]) -> None:
        for event, result in items:
            try:
                episode_content = self._build_episode_content(event, result)
                episode_name = f"Turn from {event.app_id or 'unknown'} [{event.event_id[:8]}]"

                await self._graph.add_episode(
                    name=episode_name,
                    content=episode_content,
                    group_id=group_id,
                    source_description=event.app_id or "ai-memory-gateway",
                )

                await self._db.mark_extracted(event.event_id)
                logger.debug("Extracted event %s → %d entities, %d facts",
                             event.event_id[:8], len(result.entities), len(result.facts))

            except Exception as exc:
                logger.error("Failed to write episode for event %s: %s", event.event_id[:8], exc)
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
