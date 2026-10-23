#!/usr/bin/env python3
"""
scripts/purge_sqlite_noise_rows.py
──────────────────────────────────────
Phase 2 (graph pollution) — SQLite-side noise cleanup.

Deletes rows from `events` where app_id='cowork' and either prompt or
response contains one of the Cowork internal wrapper/bookkeeping markers
(same set as _is_tool_noise() in import_cowork_sessions.py and the noise
rule in build_graph_cleanup_plan.py). Scoped to app_id='cowork' only —
these markers are Claude/Cowork tool-call wrapper artifacts and would be
a false-positive signal for any other source.

This matters beyond one-time tidiness: a backlog of not-yet-extracted
(extracted=0) noise rows imported before _is_tool_noise() was patched
will otherwise keep feeding new noise episodes into Neo4j as
extraction_worker drains the backlog. Purging them here (regardless of
extracted status) stops that trickle at the source.

Usage:
    python scripts/purge_sqlite_noise_rows.py [--db PATH] [--dry-run]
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
logger = logging.getLogger("purge-sqlite-noise")

_DEFAULT_DB = os.environ.get("SQLITE_PATH", "data/sqlite/transcripts.db")

_NOISE_MARKERS = (
    "<observed_from_primary_session>",
    "<tool_result",
    "<function_results>",
    "<system-reminder>",
    "--- MODE SWITCH: PROGRESS SUMMARY ---",
    "Condense the tool payload below to under",
)


def run(args: argparse.Namespace) -> None:
    db_path = args.db
    if not Path(db_path).exists():
        logger.error("DB not found: %s", db_path)
        sys.exit(1)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        where_clause = " OR ".join(
            ["prompt LIKE ?", "response LIKE ?"] * len(_NOISE_MARKERS)
        )
        params: list[str] = []
        for marker in _NOISE_MARKERS:
            like = f"%{marker}%"
            params.extend([like, like])

        rows = conn.execute(
            f"SELECT event_id, extracted FROM events "
            f"WHERE app_id='cowork' AND ({where_clause})",
            params,
        ).fetchall()

        total = len(rows)
        not_extracted = sum(1 for r in rows if not r["extracted"])
        already_extracted = total - not_extracted

        logger.info(
            "Noise cowork rows found: %d  (not-yet-extracted: %d, already-extracted: %d)",
            total, not_extracted, already_extracted,
        )
        if already_extracted:
            logger.info(
                "%d already-extracted rows likely have a corresponding noise episode "
                "already purged from Neo4j in the prior graph cleanup step; deleting "
                "here just cleans the SQLite side to match.",
                already_extracted,
            )
        if not_extracted:
            logger.info(
                "%d not-yet-extracted rows deleted here will NEVER reach the "
                "extraction worker — this is what stops the ongoing noise trickle.",
                not_extracted,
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
        logger.info("Deleted %d noise rows.", total)
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Delete Cowork noise rows from SQLite events table.")
    parser.add_argument("--db", default=_DEFAULT_DB, help="Path to transcripts.db")
    parser.add_argument("--dry-run", action="store_true", help="Print counts only, no writes")
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()
