#!/usr/bin/env python3
"""
import_hermes_sessions.py
─────────────────────────
Import hermes-agent (NousResearch/hermes-agent) session history into the
AI Memory Gateway.

hermes stores sessions in ~/.hermes/state.db as a SQLite database (WAL mode).
Schema (confirmed from official hermes-agent developer docs):

  sessions table:
    id TEXT PRIMARY KEY, source TEXT, user_id TEXT, model TEXT, title TEXT,
    started_at REAL, ended_at REAL, message_count INTEGER, ...

  messages table:
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT REFERENCES sessions(id),
    role TEXT,           -- "user" | "assistant" | "tool"
    content TEXT,        -- plain text (may be NULL for pure tool calls)
    tool_call_id TEXT,
    tool_calls TEXT,     -- JSON string for assistant tool-call messages
    tool_name TEXT,
    timestamp REAL,      -- Unix epoch float
    token_count INTEGER,
    finish_reason TEXT,
    reasoning TEXT,
    ...

  FTS5 virtual tables: messages_fts, messages_fts_trigram (skip these)

USAGE
  python scripts/import_hermes_sessions.py           # import new sessions
  python scripts/import_hermes_sessions.py --dry-run
  python scripts/import_hermes_sessions.py --reset   # clear state and re-import all
  python scripts/import_hermes_sessions.py --schema  # print schema and exit
  python scripts/import_hermes_sessions.py --source cli   # filter by source
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

import httpx

SCRIPT_DIR = Path(__file__).parent
PROJECT_ROOT = SCRIPT_DIR.parent
STATE_FILE = PROJECT_ROOT / "data" / "hermes_imported.json"
GATEWAY_URL = os.environ.get("AIMKGG_GATEWAY", "http://localhost:9000")
BATCH_SIZE = 20

# Default path — overridable via HERMES_HOME env var (mirrors hermes behaviour)
HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
HERMES_DB = HERMES_HOME / "state.db"


# ── Schema helpers ─────────────────────────────────────────────────────────────

def print_schema(db_path: Path) -> None:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    tables = conn.execute(
        "SELECT name, type FROM sqlite_master WHERE type IN ('table','view') ORDER BY name"
    ).fetchall()
    print(f"\nDB: {db_path}")
    for tname, ttype in tables:
        if tname.startswith("messages_fts"):
            continue  # virtual FTS tables — not useful here
        cols = conn.execute(f"PRAGMA table_info({tname})").fetchall()
        try:
            count = conn.execute(f"SELECT COUNT(*) FROM {tname}").fetchone()[0]
        except Exception:
            count = "?"
        print(f"\n  {tname} ({ttype}) — {count} rows")
        for col in cols:
            print(f"    {col[1]:30s} {col[2]}")
    conn.close()


# ── State management ───────────────────────────────────────────────────────────

def load_state() -> set[str]:
    if STATE_FILE.exists():
        try:
            return set(json.loads(STATE_FILE.read_text()))
        except Exception:
            pass
    return set()


def save_state(imported: set[str]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(sorted(imported), indent=2))


# ── Session loading ────────────────────────────────────────────────────────────

def load_sessions(db_path: Path, source_filter: str | None) -> dict[str, list[dict]]:
    """
    Load messages grouped by session_id from ~/.hermes/state.db.
    Filters to only user and assistant text messages (skips pure tool calls).
    Returns: { session_id: [ {role, content, timestamp}, ... ] }
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # Confirm schema
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}

    if "messages" not in tables:
        print(f"WARNING: 'messages' table not found. Available: {sorted(tables)}")
        print("  Run --schema to inspect the database.")
        conn.close()
        return {}

    # Optionally restrict to session IDs from a specific source
    session_ids: set[str] | None = None
    if source_filter and "sessions" in tables:
        rows = conn.execute(
            "SELECT id FROM sessions WHERE source = ?", (source_filter,)
        ).fetchall()
        session_ids = {r["id"] for r in rows}
        if not session_ids:
            print(f"No sessions found with source='{source_filter}'.")
            conn.close()
            return {}
        print(f"Filtered to {len(session_ids)} session(s) with source='{source_filter}'.")

    # Load user/assistant messages only — skip tool role and empty content
    query = """
        SELECT session_id, role, content, timestamp
        FROM messages
        WHERE role IN ('user', 'assistant')
          AND content IS NOT NULL
          AND TRIM(content) != ''
        ORDER BY session_id, timestamp, id
    """
    rows = conn.execute(query).fetchall()
    conn.close()

    sessions: dict[str, list[dict]] = {}
    for row in rows:
        sid = row["session_id"]
        if session_ids is not None and sid not in session_ids:
            continue
        sessions.setdefault(sid, []).append({
            "role": row["role"],
            "content": (row["content"] or "").strip(),
            "timestamp": row["timestamp"],
        })

    return sessions


def build_turns(messages: list[dict], session_id: str) -> list[dict]:
    """Pair consecutive user → assistant messages into RawTurn dicts."""
    turns = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg["role"] == "user":
            prompt = msg["content"]
            response = ""
            if i + 1 < len(messages) and messages[i + 1]["role"] == "assistant":
                response = messages[i + 1]["content"]
                i += 1
            if prompt and response:
                turns.append({
                    "prompt": prompt,
                    "response": response,
                    "session_id": session_id,
                })
        i += 1
    return turns


# ── Gateway POST ───────────────────────────────────────────────────────────────

def post_turns(turns: list[dict], scope: str, dry_run: bool) -> int:
    if not turns:
        return 0
    if dry_run:
        print(f"    [dry-run] would POST {len(turns)} turn(s)")
        return len(turns)
    try:
        resp = httpx.post(
            f"{GATEWAY_URL}/ingest",
            json={"source_app": "hermes", "scope": scope, "events": turns},
            timeout=60,
        )
        resp.raise_for_status()
        return resp.json().get("accepted", len(turns))
    except Exception as e:
        print(f"    ERROR: {e}", file=sys.stderr)
        return 0


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import hermes-agent sessions into AI Memory Gateway"
    )
    parser.add_argument("--scope", default="global:work")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be imported without POSTing")
    parser.add_argument("--reset", action="store_true",
                        help="Clear import state and re-import all sessions")
    parser.add_argument("--schema", action="store_true",
                        help="Print DB schema and exit")
    parser.add_argument("--source", default=None,
                        help="Filter by session source (e.g. 'cli', 'telegram'). Default: all.")
    parser.add_argument("--db", default=None,
                        help=f"Path to state.db (default: {HERMES_DB})")
    args = parser.parse_args()

    db_path = Path(args.db) if args.db else HERMES_DB

    if not db_path.exists():
        print(f"hermes state.db not found at: {db_path}")
        print(f"(Override with --db PATH or set HERMES_HOME env var)")
        print(f"\nMake sure hermes-agent is installed and you've had at least one conversation.")
        print("See: https://github.com/NousResearch/hermes-agent")
        sys.exit(0)

    print(f"Found hermes DB: {db_path}")

    if args.schema:
        print_schema(db_path)
        sys.exit(0)

    if args.reset and not args.dry_run:
        STATE_FILE.unlink(missing_ok=True)
        print("State cleared.")

    imported_ids = load_state() if not args.reset else set()

    sessions = load_sessions(db_path, source_filter=args.source)
    if not sessions:
        print("No sessions found (or no user/assistant messages with content).")
        sys.exit(0)

    print(f"Found {len(sessions)} session(s) with messages.")

    total_turns = new_sessions = skipped = 0

    for sid, messages in sessions.items():
        if sid in imported_ids:
            skipped += 1
            continue

        turns = build_turns(messages, sid)

        if not turns:
            imported_ids.add(sid)
            skipped += 1
            continue

        print(f"  Session {sid[:20]}… — {len(messages)} message(s), {len(turns)} turn(s)")

        for i in range(0, len(turns), BATCH_SIZE):
            total_turns += post_turns(turns[i : i + BATCH_SIZE], args.scope, args.dry_run)

        new_sessions += 1
        if not args.dry_run:
            imported_ids.add(sid)

    if not args.dry_run:
        save_state(imported_ids)

    print(f"\n✓  Done. New sessions: {new_sessions}, turns ingested: {total_turns}, skipped: {skipped}")


if __name__ == "__main__":
    main()
