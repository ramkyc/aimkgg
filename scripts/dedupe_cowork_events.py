#!/usr/bin/env python3
"""
scripts/dedupe_cowork_events.py
──────────────────────────────────
One-shot cleanup: removes duplicate SQLite rows created by the ingest-dedup
regression (see CLAUDE.md history) — turns re-imported under a fresh random
event_id because /ingest previously had no working content-based dedup.

Scope: app_id='cowork' only. Groups rows by content_hash (requires
scripts/backfill_content_hash.py to have been run first) and, within each
group with more than one row, keeps the earliest-inserted row (lowest
rowid) and deletes the rest.

This only cleans the SQLite transcript store. Rows that were already
extracted=1 have a corresponding duplicate episode already written to
Neo4j — deleting the SQLite row does NOT remove that episode. Graph-side
cleanup is a separate, later step.

Usage:
    python scripts/dedupe_cowork_events.py [--db PATH] [--dry-run]
"""

from __future__ import annotations

import argparse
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
logger = logging.getLogger("dedupe-cowork")

_DEFAULT_DB = os.environ.get("SQLITE_PATH", "data/sqlite/transcripts.db")


def run(args: argparse.Namespace) -> None:
    db_path = args.db
    if not Path(db_path).exists():
        logger.error("DB not found: %s", db_path)
        sys.exit(1)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        null_hash = conn.execute(
            "SELECT COUNT(*) FROM events WHERE app_id='cowork' AND content_hash IS NULL"
        ).fetchone()[0]
        if null_hash:
            logger.error(
                "%d cowork rows have no content_hash — run scripts/backfill_content_hash.py first.",
                null_hash,
            )
            sys.exit(1)

        rows = conn.execute(
            """
            WITH dup_groups AS (
              SELECT content_hash FROM events
              WHERE app_id='cowork'
              GROUP BY content_hash HAVING COUNT(*) > 1
            ),
            ranked AS (
              SELECT e.rowid AS rid, e.event_id, e.content_hash, e.extracted,
                     ROW_NUMBER() OVER (PARTITION BY e.content_hash ORDER BY e.rowid ASC) AS rn
              FROM events e JOIN dup_groups d ON e.content_hash = d.content_hash
              WHERE e.app_id='cowork'
            )
            SELECT rid, event_id, extracted FROM ranked WHERE rn > 1
            """
        ).fetchall()

        total = len(rows)
        already_extracted = sum(1 for r in rows if r["extracted"])
        not_extracted = total - already_extracted

        logger.info(
            "Duplicate cowork rows to delete: %d  (not-yet-extracted: %d, already-extracted: %d)",
            total, not_extracted, already_extracted,
        )
        if already_extracted:
            logger.info(
                "%d already-extracted duplicate rows correspond to duplicate episodes "
                "already in Neo4j — SQLite deletion alone does not remove those; "
                "that cleanup is a separate graph-side step.",
                already_extracted,
            )

        if total == 0:
            logger.info("Nothing to clean.")
            return

        if args.dry_run:
            logger.info("[DRY RUN] Would delete %d rows. No changes made.", total)
            return

        event_ids = [r["event_id"] for r in rows]
        placeholders = ",".join("?" for _ in event_ids)
        conn.execute(f"DELETE FROM events WHERE event_id IN ({placeholders})", event_ids)
        conn.commit()
        logger.info("Deleted %d duplicate cowork rows.", total)
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Delete duplicate cowork rows (content_hash-based).")
    parser.add_argument("--db", default=_DEFAULT_DB, help="Path to transcripts.db")
    parser.add_argument("--dry-run", action="store_true", help="Print counts only, no writes")
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()
