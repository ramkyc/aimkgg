#!/usr/bin/env python3
"""
scripts/backfill_summaries.py
──────────────────────────────
One-shot backfill: generates event_summary for every row in events that
currently has event_summary IS NULL.

Reads directly from SQLite (no gateway required) and writes summaries back
in place.  Safe to interrupt and re-run — already-summarised rows are
skipped.  Run after adding the event_summary column to an existing DB.

Usage:
    python scripts/backfill_summaries.py [--db PATH] [--model MODEL]
                                         [--concurrency N] [--dry-run]

Options:
    --db           Path to transcripts.db  (default: data/sqlite/transcripts.db)
    --model        Ollama model to use     (default: value of SUMMARIZE_MODEL env
                                            var, or mistral:7b)
    --concurrency  Parallel Ollama calls   (default: 3 — keeps GPU/CPU busy
                                            without overwhelming a local model)
    --dry-run      Print counts only; make no changes
    --scope        Only backfill rows with this scope (optional filter)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx

# ── Allow running from the repo root without installing the package ────────────
sys.path.insert(0, str(Path(__file__).parents[1]))

from apps.retriever.event_summarizer import summarize_turn

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("backfill")

_DEFAULT_DB = os.environ.get("SQLITE_PATH", "data/sqlite/transcripts.db")
_DEFAULT_MODEL = os.environ.get("SUMMARIZE_MODEL", "mistral:7b")


@dataclass
class Row:
    event_id: str
    prompt: str
    response: str
    scope: str | None


def _load_rows(db_path: str, scope: str | None) -> list[Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        sql = (
            "SELECT event_id, prompt, response, scope FROM events "
            "WHERE event_summary IS NULL "
            "  AND (request_type IS NULL OR request_type NOT IN ('retrieve'))"
        )
        params: list = []
        if scope:
            sql += " AND scope = ?"
            params.append(scope)
        sql += " ORDER BY timestamp ASC"
        return [
            Row(
                event_id=r["event_id"],
                prompt=r["prompt"] or "",
                response=r["response"] or "",
                scope=r["scope"],
            )
            for r in conn.execute(sql, params).fetchall()
        ]
    finally:
        conn.close()


def _write_summary(db_path: str, event_id: str, summary: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE events SET event_summary = ? WHERE event_id = ?",
            (summary, event_id),
        )
        conn.commit()
    finally:
        conn.close()


async def _process(
    row: Row,
    client: httpx.AsyncClient,
    db_path: str,
    sem: asyncio.Semaphore,
    counters: dict,
    dry_run: bool,
) -> None:
    async with sem:
        summary = await summarize_turn(row.prompt, row.response, client)
        if summary is None:
            logger.warning("  SKIP  %s (Ollama returned nothing)", row.event_id[:8])
            counters["skipped"] += 1
            return
        if not dry_run:
            _write_summary(db_path, row.event_id, summary)
        counters["done"] += 1
        scope_label = f"[{row.scope}] " if row.scope else ""
        preview = summary[:80].replace("\n", " ")
        logger.info("  OK  %s%s  →  %s…", scope_label, row.event_id[:8], preview)


async def run(args: argparse.Namespace) -> None:
    db_path = args.db
    if not Path(db_path).exists():
        logger.error("DB not found: %s", db_path)
        sys.exit(1)

    rows = _load_rows(db_path, args.scope)
    total = len(rows)

    if total == 0:
        logger.info("Nothing to backfill — all rows already have event_summary.")
        return

    scope_note = f" (scope={args.scope})" if args.scope else ""
    logger.info("Rows to backfill%s: %d", scope_note, total)

    if args.dry_run:
        logger.info("[DRY RUN] Would summarise %d rows with model=%s", total, args.model)
        return

    # Override the model if --model was passed explicitly
    if args.model != _DEFAULT_MODEL:
        os.environ["SUMMARIZE_MODEL"] = args.model
        # Re-import so the module picks up the new env var
        import importlib
        import apps.retriever.event_summarizer as _esmod
        importlib.reload(_esmod)
        from apps.retriever.event_summarizer import summarize_turn as _st  # noqa: F401
        globals()["summarize_turn"] = _st

    sem = asyncio.Semaphore(args.concurrency)
    counters: dict = {"done": 0, "skipped": 0}

    async with httpx.AsyncClient() as client:
        tasks = [
            _process(row, client, db_path, sem, counters, dry_run=False)
            for row in rows
        ]
        await asyncio.gather(*tasks)

    logger.info(
        "Done. Summarised: %d  |  Skipped (Ollama failure): %d  |  Total: %d",
        counters["done"],
        counters["skipped"],
        total,
    )
    if counters["skipped"]:
        logger.info("Re-run the script to retry skipped rows.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill event_summary for existing DB rows.")
    parser.add_argument("--db", default=_DEFAULT_DB, help="Path to transcripts.db")
    parser.add_argument("--model", default=_DEFAULT_MODEL, help="Ollama model to use")
    parser.add_argument("--concurrency", type=int, default=3, help="Parallel Ollama calls")
    parser.add_argument("--scope", default=None, help="Only backfill this scope")
    parser.add_argument("--dry-run", action="store_true", help="Print counts only, no writes")
    args = parser.parse_args()

    asyncio.run(run(args))


if __name__ == "__main__":
    main()
