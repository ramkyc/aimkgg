#!/usr/bin/env python3
"""
import_opencode_sessions.py
───────────────────────────
Import opencode (sst/opencode) session history into the AI Memory Gateway.

opencode stores sessions in ~/.opencode/opencode.db as a SQLite database.
Schema (confirmed from sst/opencode source at github.com/sst/opencode):

  message table:
    id TEXT, session_id TEXT, data TEXT (JSON), time_created INTEGER, time_updated INTEGER

  The data JSON contains: { "id", "sessionID", "role": "user"|"assistant", ... }
  Parts (text, tool-call, etc.) may be inline in data["parts"] or in a separate table.

  part table:
    id TEXT, session_id TEXT, message_id TEXT, data TEXT (JSON), time_created INTEGER

  Part data JSON for text: { "type": "text", "text": "..." }

USAGE
  python scripts/import_opencode_sessions.py           # import new sessions
  python scripts/import_opencode_sessions.py --dry-run
  python scripts/import_opencode_sessions.py --reset   # clear state and re-import all
  python scripts/import_opencode_sessions.py --schema  # print discovered schema and exit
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
STATE_FILE = PROJECT_ROOT / "data" / "opencode_imported.json"
GATEWAY_URL = os.environ.get("AIMKGG_GATEWAY", "http://localhost:9000")
BATCH_SIZE = 20

# opencode stores data in ~/.opencode/ on all platforms
OPENCODE_DB_CANDIDATES = [
    Path.home() / ".opencode" / "opencode.db",
    Path.home() / ".local" / "share" / "opencode" / "opencode.db",
    Path.home() / "Library" / "Application Support" / "opencode" / "opencode.db",
]


# ── Database discovery ─────────────────────────────────────────────────────────

def find_db() -> Path | None:
    for candidate in OPENCODE_DB_CANDIDATES:
        if candidate.exists():
            return candidate
    return None


def print_schema(db_path: Path) -> None:
    """Print the full schema for debugging."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    print(f"\nDB: {db_path}")
    print(f"Tables: {[t[0] for t in tables]}\n")
    for (tname,) in tables:
        cols = conn.execute(f"PRAGMA table_info({tname})").fetchall()
        print(f"  {tname}:")
        for col in cols:
            print(f"    {col[1]} {col[2]}")
        # Sample first row
        try:
            sample = conn.execute(f"SELECT * FROM {tname} LIMIT 1").fetchone()
            if sample:
                print(f"    [sample row keys present]")
        except Exception:
            pass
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


# ── Text extraction ────────────────────────────────────────────────────────────

def extract_text_from_parts(parts_data: list[dict]) -> str:
    """Extract readable text from opencode part objects."""
    texts = []
    for part in parts_data:
        ptype = part.get("type", "")
        if ptype == "text":
            t = part.get("text", "")
            if t:
                texts.append(t.strip())
        # Skip tool-call, tool-result, step-start, reasoning, etc.
    return "\n".join(texts)


def extract_message_text(data_json: str, message_id: str,
                         parts_by_message: dict[str, list[dict]]) -> str:
    """
    Extract text content from a message.
    Tries three strategies in order:
      1. Inline 'parts' array inside the message data JSON
      2. Parts table lookup (parts_by_message keyed by message_id)
      3. Direct 'content' field (older schema fallback)
    """
    try:
        data = json.loads(data_json)
    except Exception:
        return ""

    # Strategy 1: inline parts in message data JSON
    inline_parts = data.get("parts", [])
    if inline_parts:
        text = extract_text_from_parts(inline_parts)
        if text:
            return text

    # Strategy 2: separate part table rows
    parts = parts_by_message.get(message_id, [])
    if parts:
        text = extract_text_from_parts(parts)
        if text:
            return text

    # Strategy 3: direct content field (older schema or plain messages)
    return (data.get("content") or "").strip()


# ── Session parsing ────────────────────────────────────────────────────────────

def load_sessions(db_path: Path) -> dict[str, list[dict]]:
    """
    Load all user/assistant messages from the opencode DB, grouped by session_id.
    Returns: { session_id: [ {role, text, time_created, message_id}, ... ] }
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # Discover tables
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}

    if "message" not in tables:
        print(f"WARNING: 'message' table not found in {db_path}.")
        print(f"  Available tables: {sorted(tables)}")
        print("  Run --schema to inspect the database.")
        conn.close()
        return {}

    # Load parts into a dict keyed by message_id for fast lookup
    parts_by_message: dict[str, list[dict]] = {}
    if "part" in tables:
        for row in conn.execute(
            "SELECT message_id, data FROM part ORDER BY message_id, time_created"
        ).fetchall():
            mid = row["message_id"]
            try:
                pdata = json.loads(row["data"])
            except Exception:
                continue
            parts_by_message.setdefault(mid, []).append(pdata)

    # Load messages ordered by session and creation time
    rows = conn.execute(
        "SELECT id, session_id, data, time_created FROM message ORDER BY session_id, time_created"
    ).fetchall()
    conn.close()

    sessions: dict[str, list[dict]] = {}
    for row in rows:
        try:
            mdata = json.loads(row["data"])
        except Exception:
            continue

        role = mdata.get("role", "")
        if role not in ("user", "assistant"):
            continue

        text = extract_message_text(row["data"], row["id"], parts_by_message)
        if not text:
            continue

        entry = {
            "role": role,
            "text": text,
            "time_created": row["time_created"],
            "message_id": row["id"],
        }
        sessions.setdefault(row["session_id"], []).append(entry)

    return sessions


def build_turns(messages: list[dict], session_id: str) -> list[dict]:
    """Pair consecutive user → assistant messages into RawTurn dicts."""
    turns = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg["role"] == "user":
            prompt = msg["text"]
            response = ""
            if i + 1 < len(messages) and messages[i + 1]["role"] == "assistant":
                response = messages[i + 1]["text"]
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
            json={"source_app": "opencode", "scope": scope, "events": turns},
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
        description="Import opencode sessions into AI Memory Gateway"
    )
    parser.add_argument("--scope", default="global:work")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be imported without POSTing")
    parser.add_argument("--reset", action="store_true",
                        help="Clear import state and re-import all sessions")
    parser.add_argument("--schema", action="store_true",
                        help="Print DB schema and exit (useful for debugging)")
    args = parser.parse_args()

    db_path = find_db()
    if not db_path:
        print("opencode not installed or no sessions found.")
        print("Checked:")
        for c in OPENCODE_DB_CANDIDATES:
            print(f"  {c}")
        print("\nInstall opencode (https://opencode.ai), have some conversations,")
        print("then re-run this script.")
        sys.exit(0)

    print(f"Found opencode DB: {db_path}")

    if args.schema:
        print_schema(db_path)
        sys.exit(0)

    if args.reset and not args.dry_run:
        STATE_FILE.unlink(missing_ok=True)
        print("State cleared.")

    imported_ids = load_state() if not args.reset else set()

    sessions = load_sessions(db_path)
    if not sessions:
        print("No sessions found (or no user/assistant messages).")
        sys.exit(0)

    print(f"Found {len(sessions)} session(s) in DB.")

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
