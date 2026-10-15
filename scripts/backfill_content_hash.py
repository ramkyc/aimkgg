#!/usr/bin/env python3
"""
scripts/backfill_content_hash.py
──────────────────────────────────
One-shot backfill: populates content_hash for every row in events that
currently has content_hash IS NULL.

content_hash = sha256(f"{app_id}|{session_id}|{prompt}|{response}") — the
same formula apps/gateway/router.py's _content_hash() uses for new /ingest
turns. Running this against legacy rows (which only ever had a random-UUID
event_id) is what makes content_hash_exists() actually catch re-submitted
duplicates, instead of only matching rows written after the fix.

Reads/writes directly against SQLite (no gateway required). Safe to
interrupt and re-run — already-hashed rows are skipped. Commits in batches
so it doesn't hold a single long-running write transaction against the live
gateway process.

Usage:
    python scripts/backfill_content_hash.py [--db PATH] [--batch-size N] [--dry-run]
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import sqlite3
import sys
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("backfill-content-hash")

_DEFAULT_DB = os.environ.get("SQLITE_PATH", "data/sqlite/transcripts.db")


def _content_hash(app_id: str | None, session_id: str | None, prompt: str, response: str) -> str:
    key = f"{app_id or ''}|{session_id or ''}|{prompt}|{response}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def run(args: argparse.Namespace) -> None:
    db_path = args.db
    if not Path(db_path).exists():
        logger.error("DB not found: %s", db_path)
        sys.exit(1)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT event_id, app_id, session_id, prompt, response "
            "FROM events WHERE content_hash IS NULL"
        ).fetchall()
        total = len(rows)

        if total == 0:
            logger.info("Nothing to backfill — all rows already have content_hash.")
            return

        logger.info("Rows to backfill: %d", total)
        if args.dry_run:
            logger.info("[DRY RUN] Would compute + write content_hash for %d rows", total)
            return

        done = 0
        for i in range(0, total, args.batch_size):
            batch = rows[i:i + args.batch_size]
            updates = [
                (
                    _content_hash(r["app_id"], r["session_id"], r["prompt"] or "", r["response"] or ""),
                    r["event_id"],
                )
                for r in batch
            ]
            conn.executemany(
                "UPDATE events SET content_hash = ? WHERE event_id = ?", updates
            )
            conn.commit()
            done += len(batch)
            logger.info("  %d / %d", done, total)

        logger.info("Done. Backfilled content_hash on %d rows.", done)
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill content_hash for existing DB rows.")
    parser.add_argument("--db", default=_DEFAULT_DB, help="Path to transcripts.db")
    parser.add_argument("--batch-size", type=int, default=1000, help="Rows per commit batch")
    parser.add_argument("--dry-run", action="store_true", help="Print counts only, no writes")
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()
