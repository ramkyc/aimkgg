#!/usr/bin/env python3
"""
fix_cowork_scopes.py
────────────────────
One-shot repair script: re-scopes cowork events in SQLite that were
bulk-imported with the wrong scope (project:aimkgg instead of the
project they actually came from).

This script:
  1. Reads data/cowork_imported.json to get the known session IDs
  2. For each session ID, finds the JSONL file on disk to infer the correct scope
  3. Updates events in SQLite where app_id='cowork' and scope='project:aimkgg'
     but the session's project path does NOT map to aimkgg

Run once from the project root:
  python scripts/fix_cowork_scopes.py --dry-run   # preview changes
  python scripts/fix_cowork_scopes.py             # apply changes
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

SCRIPT_DIR   = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
STATE_FILE   = PROJECT_ROOT / "data" / "cowork_imported.json"
DB_PATH      = PROJECT_ROOT / "data" / "sqlite" / "transcripts.db"

SESSIONS_DIRS = [
    Path.home() / ".claude" / "projects",
    Path.home() / "Library" / "Application Support" / "Claude" / "local-agent-mode-sessions",
]


def _scope_from_session_path(path: Path) -> str:
    parent = path.parent.name
    if not (parent.startswith("-Users-") or parent.startswith("-home-")):
        return "global:work"
    marker = "-Developer-"
    if marker not in parent:
        return "global:work"
    after_dev = parent.split(marker, 1)[1]
    project_name = after_dev.split("-")[0]
    return f"project:{project_name}" if project_name else "global:work"


def build_session_scope_map() -> dict[str, str]:
    """Map session_id → correct scope by scanning JSONL files on disk."""
    mapping: dict[str, str] = {}
    for sessions_dir in SESSIONS_DIRS:
        if not sessions_dir.exists():
            continue
        for p in sessions_dir.rglob("*.jsonl"):
            if any(part in {"outputs", "uploads"} for part in p.parts):
                continue
            scope = _scope_from_session_path(p)
            mapping[p.stem] = scope
    return mapping


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-scope mis-tagged cowork events in SQLite")
    parser.add_argument("--dry-run", action="store_true", help="Show changes without applying them")
    args = parser.parse_args()

    print("Building session → scope map from disk...")
    scope_map = build_session_scope_map()
    print(f"  Found {len(scope_map)} sessions on disk")

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    # Find all cowork events stored under project:aimkgg
    rows = conn.execute(
        "SELECT event_id, session_id, scope FROM events "
        "WHERE app_id = 'cowork' AND scope = 'project:aimkgg'"
    ).fetchall()
    print(f"  Found {len(rows)} cowork events currently under project:aimkgg")

    updates: dict[str, list[str]] = {}  # correct_scope → [event_ids]
    unknown = 0

    for row in rows:
        sid = row["session_id"] or ""
        correct = scope_map.get(sid)
        if correct is None:
            unknown += 1
            continue
        if correct == "project:aimkgg":
            continue   # already correct, skip
        updates.setdefault(correct, []).append(row["event_id"])

    # Summary
    print("\nProposed scope corrections:")
    for scope, ids in sorted(updates.items()):
        print(f"  project:aimkgg → {scope!r:35s}  ({len(ids)} events)")
    print(f"  Already correct (genuinely aimkgg):  {len(rows) - sum(len(v) for v in updates.values()) - unknown}")
    if unknown:
        print(f"  Session file not found on disk:      {unknown} (left unchanged)")

    if not updates:
        print("\nNothing to fix.")
        conn.close()
        return

    total = sum(len(v) for v in updates.values())
    if args.dry_run:
        print(f"\n[DRY RUN] Would update {total} events. Re-run without --dry-run to apply.")
        conn.close()
        return

    print(f"\nApplying {total} updates...")
    for correct_scope, event_ids in updates.items():
        # Batch update in chunks of 500
        for i in range(0, len(event_ids), 500):
            chunk = event_ids[i:i+500]
            placeholders = ",".join("?" * len(chunk))
            conn.execute(
                f"UPDATE events SET scope = ? WHERE event_id IN ({placeholders})",
                [correct_scope] + chunk,
            )
    conn.commit()
    conn.close()
    print(f"Done. {total} events re-scoped.")
    print("\nNote: Graphiti graph entities/facts extracted from these sessions")
    print("cannot be re-scoped retroactively. The graph will self-correct over")
    print("time as new relevant sessions are ingested with correct scopes.")
    print("Run Option A (MIN_FACT_CONFIDENCE) to suppress low-signal facts in the meantime.")


if __name__ == "__main__":
    main()
