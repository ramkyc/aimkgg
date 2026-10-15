"""
data/db.py
──────────
Async SQLite transcript store.
Creates the events and sessions tables on first run.
Provides async save/query methods used by the gateway router and extraction worker.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import aiosqlite

from schemas.events import EventRecord, SessionRecord

logger = logging.getLogger(__name__)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
  event_id        TEXT PRIMARY KEY,
  timestamp       TEXT NOT NULL,
  user_id         TEXT,
  agent_id        TEXT,
  app_id          TEXT,
  session_id      TEXT,
  conversation_id TEXT,
  scope           TEXT,
  cwd             TEXT,
  prompt          TEXT NOT NULL,
  response        TEXT NOT NULL,
  model_used      TEXT,
  attachments     TEXT DEFAULT '[]',
  tags            TEXT DEFAULT '[]',
  extracted       INTEGER DEFAULT 0,
  request_type    TEXT,
  mem_facts       INTEGER DEFAULT 0,
  mem_nodes       INTEGER DEFAULT 0,
  mem_episodes    INTEGER DEFAULT 0,
  mem_snippets    INTEGER DEFAULT 0,
  retrieval_ms    INTEGER,
  event_summary   TEXT,
  content_hash    TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
  session_id  TEXT PRIMARY KEY,
  app_id      TEXT,
  scope       TEXT,
  started_at  TEXT NOT NULL,
  ended_at    TEXT,
  summary     TEXT,
  event_count INTEGER DEFAULT 0
);
"""

_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_events_scope        ON events(scope);
CREATE INDEX IF NOT EXISTS idx_events_extracted    ON events(extracted);
CREATE INDEX IF NOT EXISTS idx_events_timestamp    ON events(timestamp);
CREATE INDEX IF NOT EXISTS idx_events_session      ON events(session_id);
CREATE INDEX IF NOT EXISTS idx_events_content_hash ON events(content_hash);
"""


class TranscriptStore:
    def __init__(self, db_path: str | None = None) -> None:
        self._path = db_path or os.environ.get("SQLITE_PATH", "data/sqlite/transcripts.db")
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)

    async def initialise(self) -> None:
        """Create tables, run column migrations, then create indexes (which may
        reference columns added by the migration — order matters on existing DBs)."""
        async with aiosqlite.connect(self._path) as conn:
            await conn.executescript(_SCHEMA_SQL)
            await self._migrate_columns(conn)
            await conn.executescript(_INDEX_SQL)
            await conn.commit()
        logger.info("TranscriptStore initialised at %s", self._path)

    async def _migrate_columns(self, conn) -> None:
        """
        Add new columns to the events table for existing databases.
        Uses try/except because SQLite has no 'ADD COLUMN IF NOT EXISTS'.
        """
        new_columns = [
            ("request_type",  "TEXT"),
            ("mem_facts",     "INTEGER DEFAULT 0"),
            ("mem_nodes",     "INTEGER DEFAULT 0"),
            ("mem_episodes",  "INTEGER DEFAULT 0"),
            ("mem_snippets",  "INTEGER DEFAULT 0"),
            ("retrieval_ms",  "INTEGER"),
            ("event_summary", "TEXT"),
            ("content_hash",  "TEXT"),
        ]
        for col, typedef in new_columns:
            try:
                await conn.execute(f"ALTER TABLE events ADD COLUMN {col} {typedef}")
            except Exception:
                pass  # Column already exists — safe to ignore

    async def save_event(self, record: EventRecord) -> None:
        """Insert a new event row."""
        async with aiosqlite.connect(self._path) as conn:
            await conn.execute(
                """
                INSERT OR IGNORE INTO events (
                  event_id, timestamp, user_id, agent_id, app_id,
                  session_id, conversation_id, scope, cwd,
                  prompt, response, model_used, attachments, tags, extracted,
                  request_type, mem_facts, mem_nodes, mem_episodes, mem_snippets, retrieval_ms,
                  event_summary, content_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.event_id,
                    record.timestamp,
                    record.user_id,
                    record.agent_id,
                    record.app_id,
                    record.session_id,
                    record.conversation_id,
                    record.scope,
                    record.cwd,
                    record.prompt,
                    record.response,
                    record.model_used,
                    json.dumps(record.attachments),
                    json.dumps(record.tags),
                    int(record.extracted),
                    record.request_type,
                    record.mem_facts,
                    record.mem_nodes,
                    record.mem_episodes,
                    record.mem_snippets,
                    record.retrieval_ms,
                    record.event_summary,
                    record.content_hash,
                ),
            )
            await conn.commit()

    async def event_exists(self, event_id: str) -> bool:
        """Return True if an event with this ID is already stored."""
        async with aiosqlite.connect(self._path) as conn:
            cursor = await conn.execute(
                "SELECT 1 FROM events WHERE event_id = ? LIMIT 1", (event_id,)
            )
            row = await cursor.fetchone()
        return row is not None

    async def content_hash_exists(self, content_hash: str) -> bool:
        """Return True if an event with this content_hash is already stored.

        This is the real dedup check for /ingest: event_id is a random UUID
        per row (including on the ~26k+ legacy rows), so it can never match a
        re-submitted turn. content_hash is deterministic from
        (app_id, session_id, prompt, response) and is backfilled onto legacy
        rows, so it's the only key that dedups correctly across re-imports.
        """
        async with aiosqlite.connect(self._path) as conn:
            cursor = await conn.execute(
                "SELECT 1 FROM events WHERE content_hash = ? LIMIT 1", (content_hash,)
            )
            row = await cursor.fetchone()
        return row is not None

    async def mark_extracted(self, event_id: str) -> None:
        """Mark an event as extracted into the knowledge graph."""
        async with aiosqlite.connect(self._path) as conn:
            await conn.execute(
                "UPDATE events SET extracted = 1 WHERE event_id = ?",
                (event_id,),
            )
            await conn.commit()

    async def get_unextracted(self, limit: int = 10) -> list[EventRecord]:
        """Return up to `limit` events not yet extracted into the graph."""
        async with aiosqlite.connect(self._path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                "SELECT * FROM events WHERE extracted = 0 ORDER BY timestamp ASC LIMIT ?",
                (limit,),
            )
            rows = await cursor.fetchall()
        return [
            EventRecord(
                event_id=row["event_id"],
                timestamp=row["timestamp"],
                user_id=row["user_id"],
                agent_id=row["agent_id"],
                app_id=row["app_id"],
                session_id=row["session_id"],
                conversation_id=row["conversation_id"],
                scope=row["scope"],
                cwd=row["cwd"],
                prompt=row["prompt"],
                response=row["response"],
                model_used=row["model_used"],
                attachments=json.loads(row["attachments"] or "[]"),
                tags=json.loads(row["tags"] or "[]"),
                extracted=bool(row["extracted"]),
            )
            for row in rows
        ]

    async def get_events_for_scope(
        self,
        scope: str,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """Fetch recent events for a given scope (for debugging / admin)."""
        async with aiosqlite.connect(self._path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                "SELECT event_id, timestamp, prompt, response, model_used, extracted "
                "FROM events WHERE scope = ? ORDER BY timestamp DESC LIMIT ? OFFSET ?",
                (scope, limit, offset),
            )
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def health_check(self) -> bool:
        try:
            async with aiosqlite.connect(self._path) as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    async def prune_ephemeral_events(self, older_than_days: int = 7) -> int:
        """
        Delete extracted ephemeral events older than `older_than_days` from SQLite.
        Ephemeral events were identified during extraction as short-lived information
        (greetings, one-off questions, trivial remarks) and carry no lasting signal.
        Only already-extracted rows are pruned — unextracted ones are left for the worker.
        Returns the number of rows deleted.
        """
        async with aiosqlite.connect(self._path) as conn:
            cursor = await conn.execute(
                """
                DELETE FROM events
                WHERE extracted = 1
                  AND timestamp < datetime('now', ? || ' days')
                  AND (
                      tags LIKE '%ephemeral%'
                      OR (
                          app_id IS NOT NULL
                          AND timestamp < datetime('now', ? || ' days')
                          AND extracted = 1
                          AND LENGTH(prompt) < 80
                          AND LENGTH(response) < 80
                      )
                  )
                """,
                (f"-{older_than_days}", f"-{older_than_days}"),
            )
            await conn.commit()
            deleted = cursor.rowcount
        if deleted:
            logger.info("Pruned %d ephemeral event(s) older than %d days", deleted, older_than_days)
        return deleted

    async def prune_old_extracted_events(self, older_than_days: int = 180) -> int:
        """
        Delete extracted events older than `older_than_days` from the SQLite store.
        The knowledge graph (Neo4j/Graphiti) retains the extracted facts and entities,
        so these rows are no longer needed for extraction. Raw transcripts this old
        are also unlikely to be useful for semantic snippet search.
        Returns the number of rows deleted.
        """
        async with aiosqlite.connect(self._path) as conn:
            cursor = await conn.execute(
                """
                DELETE FROM events
                WHERE extracted = 1
                  AND timestamp < datetime('now', ? || ' days')
                """,
                (f"-{older_than_days}",),
            )
            await conn.commit()
            deleted = cursor.rowcount
        if deleted:
            logger.info("Pruned %d old extracted event(s) older than %d days", deleted, older_than_days)
        return deleted

    async def get_recent_injections(
        self,
        limit: int = 30,
        scope: str | None = None,
    ) -> list[dict]:
        """
        Return recent /chat and /retrieve events with injection quality stats.
        These are the events where memory context was actually retrieved and
        injected into a model prompt.
        """
        conditions = ["retrieval_ms IS NOT NULL"]
        params: list = []
        if scope:
            conditions.append("scope = ?")
            params.append(scope)
        where = "WHERE " + " AND ".join(conditions)
        sql = (
            f"SELECT event_id, timestamp, app_id, scope, request_type, "
            f"SUBSTR(prompt, 1, 120) as prompt_preview, "
            f"mem_facts, mem_nodes, mem_episodes, mem_snippets, retrieval_ms, extracted "
            f"FROM events {where} ORDER BY timestamp DESC LIMIT ?"
        )
        params.append(limit)
        async with aiosqlite.connect(self._path) as conn:
            conn.row_factory = aiosqlite.Row
            rows = await (await conn.execute(sql, params)).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "timestamp": r["timestamp"],
                "app": r["app_id"] or "(unknown)",
                "scope": r["scope"] or "(none)",
                "request_type": r["request_type"] or "chat",
                "prompt_preview": r["prompt_preview"],
                "mem_facts": r["mem_facts"] or 0,
                "mem_nodes": r["mem_nodes"] or 0,
                "mem_episodes": r["mem_episodes"] or 0,
                "mem_snippets": r["mem_snippets"] or 0,
                "retrieval_ms": r["retrieval_ms"],
                "total_injected": (r["mem_facts"] or 0) + (r["mem_nodes"] or 0)
                                  + (r["mem_episodes"] or 0) + (r["mem_snippets"] or 0),
                "extracted": bool(r["extracted"]),
            }
            for r in rows
        ]

    async def get_admin_stats(self) -> dict:
        """
        Aggregate stats for the admin dashboard.
        Returns counts by status, source app, and scope, plus the extraction backlog.
        """
        async with aiosqlite.connect(self._path) as conn:
            conn.row_factory = aiosqlite.Row

            # Total events + extracted split
            row = await (await conn.execute(
                "SELECT COUNT(*) as total, "
                "SUM(CASE WHEN extracted=1 THEN 1 ELSE 0 END) as done, "
                "SUM(CASE WHEN extracted=0 THEN 1 ELSE 0 END) as pending "
                "FROM events"
            )).fetchone()
            total = row["total"] or 0
            done = row["done"] or 0
            pending = row["pending"] or 0

            # Breakdown by source app
            by_app_rows = await (await conn.execute(
                "SELECT app_id, COUNT(*) as cnt, "
                "SUM(CASE WHEN extracted=1 THEN 1 ELSE 0 END) as extracted "
                "FROM events GROUP BY app_id ORDER BY cnt DESC"
            )).fetchall()

            # Breakdown by scope
            by_scope_rows = await (await conn.execute(
                "SELECT scope, COUNT(*) as cnt "
                "FROM events GROUP BY scope ORDER BY cnt DESC"
            )).fetchall()

            # Most recent ingestion timestamp
            latest_row = await (await conn.execute(
                "SELECT MAX(timestamp) as latest FROM events"
            )).fetchone()

            # Events ingested in last 24h
            last24h_row = await (await conn.execute(
                "SELECT COUNT(*) as cnt FROM events "
                "WHERE timestamp >= datetime('now', '-1 day')"
            )).fetchone()

        return {
            "totals": {
                "events": total,
                "extracted": done,
                "pending_extraction": pending,
                "extraction_pct": round(done / total * 100, 1) if total else 0,
            },
            "last_24h": last24h_row["cnt"] if last24h_row else 0,
            "latest_event": latest_row["latest"] if latest_row else None,
            "by_source": [
                {
                    "app": r["app_id"] or "(unknown)",
                    "total": r["cnt"],
                    "extracted": r["extracted"] or 0,
                }
                for r in by_app_rows
            ],
            "by_scope": [
                {"scope": r["scope"] or "(none)", "total": r["cnt"]}
                for r in by_scope_rows
            ],
        }

    async def get_recent_events(
        self,
        limit: int = 30,
        scope: str | None = None,
        app_id: str | None = None,
        extracted: bool | None = None,
    ) -> list[dict]:
        """Return recent events for the admin feed, with optional filters."""
        conditions: list[str] = []
        params: list = []
        if scope:
            conditions.append("scope = ?")
            params.append(scope)
        if app_id:
            conditions.append("app_id = ?")
            params.append(app_id)
        if extracted is not None:
            conditions.append("extracted = ?")
            params.append(int(extracted))

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = (
            f"SELECT event_id, timestamp, app_id, scope, "
            f"SUBSTR(prompt, 1, 120) as prompt_preview, extracted "
            f"FROM events {where} ORDER BY timestamp DESC LIMIT ?"
        )
        params.append(limit)

        async with aiosqlite.connect(self._path) as conn:
            conn.row_factory = aiosqlite.Row
            rows = await (await conn.execute(sql, params)).fetchall()

        return [
            {
                "event_id": r["event_id"],
                "timestamp": r["timestamp"],
                "app": r["app_id"] or "(unknown)",
                "scope": r["scope"] or "(none)",
                "prompt_preview": r["prompt_preview"],
                "extracted": bool(r["extracted"]),
            }
            for r in rows
        ]
