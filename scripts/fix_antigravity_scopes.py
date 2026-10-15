#!/usr/bin/env python3
"""
fix_antigravity_scopes.py
─────────────────────────
Re-scopes already-ingested Antigravity events in SQLite and Neo4j.
Infers the correct project-specific scope from each session's transcript on disk,
updates SQLite, clears the old episodes from Neo4j, and marks the events
as unextracted so the gateway automatically re-extracts them into the correct scopes.

Usage:
  python scripts/fix_antigravity_scopes.py --dry-run
  python scripts/fix_antigravity_scopes.py
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

# Load project roots and paths
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
DB_PATH = PROJECT_ROOT / "data" / "sqlite" / "transcripts.db"
ENV_FILE = PROJECT_ROOT / ".env"

ANTIGRAW_DIRS = [
    Path.home() / ".gemini" / "antigravity" / "brain",
    Path.home() / ".gemini" / "antigravity-backup" / "brain",
    Path.home() / ".gemini" / "antigravity-ide" / "brain",
]
DEFAULT_SCOPE = "global:work"


def load_env_vars() -> dict[str, str]:
    """Parse .env file manually to get Neo4j connection details."""
    env = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip("'\"")
    return env


def infer_antigravity_scope(path: Path) -> str:
    """Infer the correct scope by scanning transcript for Developer workspace paths."""
    pattern = re.compile(r"/Users/[^/]+/Developer/([a-zA-Z0-9_\-]+)")
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = pattern.search(line)
                if m:
                    return f"project:{m.group(1)}"
    except Exception as exc:
        print(f"  WARNING: Could not parse {path}: {exc}", file=sys.stderr)
    return DEFAULT_SCOPE


def find_session_transcripts() -> dict[str, Path]:
    """Build a mapping of session_id -> transcript.jsonl path."""
    mapping = {}
    seen_ids = set()
    for d in ANTIGRAW_DIRS:
        expanded = d.expanduser()
        if not expanded.exists():
            continue
        for p in expanded.glob("**/transcript.jsonl"):
            convo_id = p.parents[2].name
            if convo_id in seen_ids:
                continue
            seen_ids.add(convo_id)
            mapping[convo_id] = p
    return mapping


def delete_neo4j_episodes(neo4j_uri: str, auth: tuple[str, str]) -> int:
    """Delete old antigravity episodes under global-work in Neo4j."""
    try:
        from neo4j import GraphDatabase
    except ImportError:
        print("  WARNING: 'neo4j' library not installed. Skipping Neo4j cleanup.")
        return 0

    try:
        driver = GraphDatabase.driver(neo4j_uri, auth=auth)
        with driver.session() as session:
            # Delete episodic nodes created by antigravity that were mapped to global-work
            query = (
                "MATCH (n:Episodic) "
                "WHERE n.source_description = 'antigravity' AND n.group_id = 'global-work' "
                "WITH n, count(n) as cnt "
                "DETACH DELETE n "
                "RETURN sum(cnt) as deleted"
            )
            res = session.run(query).single()
            deleted = res["deleted"] if res else 0
            driver.close()
            return deleted if deleted is not None else 0
    except Exception as exc:
        print(f"  WARNING: Neo4j connection failed ({exc}). Skipping Neo4j cleanup.")
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-scope and re-extract historical Antigravity sessions")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without executing them")
    args = parser.parse_args()

    print("Scanning Antigravity directories on disk...")
    transcripts = find_session_transcripts()
    print(f"  Found {len(transcripts)} session transcripts on disk.")

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    rows = conn.execute(
        "SELECT event_id, session_id, scope, extracted FROM events WHERE app_id = 'antigravity'"
    ).fetchall()
    print(f"  Found {len(rows)} Antigravity events in transcripts database.")

    if not rows:
        print("\nNo Antigravity events found in database.")
        conn.close()
        return

    updates: dict[str, list[str]] = {}  # target_scope -> [event_ids]
    to_reextract: list[str] = []

    for row in rows:
        sid = row["session_id"]
        ev_id = row["event_id"]
        
        path = transcripts.get(sid)
        if not path:
            continue
        
        correct_scope = infer_antigravity_scope(path)
        if correct_scope != row["scope"]:
            updates.setdefault(correct_scope, []).append(ev_id)
            to_reextract.append(ev_id)
        elif row["extracted"] == 0:
            # Already has correct scope but needs extraction
            to_reextract.append(ev_id)

    total_updates = sum(len(v) for v in updates.values())
    if not total_updates:
        print("\nAll historical Antigravity events are already mapped to their correct scopes.")
        conn.close()
        return

    print("\nProposed scope corrections:")
    for scope, ids in sorted(updates.items()):
        print(f"  {DEFAULT_SCOPE} → {scope:35s} ({len(ids)} events)")

    if args.dry_run:
        print(f"\n[DRY RUN] Would update {total_updates} events and queue them for re-extraction.")
        conn.close()
        return

    # Apply SQLite updates
    print(f"\nUpdating {total_updates} events in SQLite...")
    for correct_scope, event_ids in updates.items():
        for i in range(0, len(event_ids), 500):
            chunk = event_ids[i:i+500]
            placeholders = ",".join("?" * len(chunk))
            conn.execute(
                f"UPDATE events SET scope = ?, extracted = 0 WHERE event_id IN ({placeholders})",
                [correct_scope] + chunk,
            )
    conn.commit()
    conn.close()
    print("✓ SQLite database updated and events marked as unextracted.")

    # Apply Neo4j updates
    env = load_env_vars()
    neo4j_uri = env.get("NEO4J_URI", "bolt://localhost:7687")
    neo4j_user = env.get("NEO4J_USER", "neo4j")
    neo4j_pass = env.get("NEO4J_PASSWORD", "aimkgg_local_secret")
    
    print("\nCleaning up old Neo4j episodes under 'global-work'...")
    deleted = delete_neo4j_episodes(neo4j_uri, (neo4j_user, neo4j_pass))
    if deleted:
        print(f"✓ Deleted {deleted} outdated episodes from Neo4j.")
    else:
        print("  No outdated episodes deleted (or skipped).")

    print("\n✓ Success! The gateway extraction worker will automatically re-extract")
    print("  these events into their correct project scopes within 35 seconds.")
    print("  You can monitor this on the admin dashboard events feed.")


if __name__ == "__main__":
    main()
