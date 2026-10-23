#!/usr/bin/env python3
"""
import_cowork_sessions.py
─────────────────────────
Ingest Cowork (Claude desktop agent) session transcripts into the aimkgg
memory gateway.  Reads the JSONL files that Cowork writes to
~/.claude/projects/ and POSTs user/assistant turns to the /ingest endpoint.

State tracking
──────────────
Already-imported session IDs are recorded in data/cowork_imported.json so
each session is processed exactly once across repeated runs.

Usage
─────
  # Import all new sessions (run from the aimkgg/ directory)
  python scripts/import_cowork_sessions.py

  # Dry run — show what would be imported without sending anything
  python scripts/import_cowork_sessions.py --dry-run

  # Import sessions from last N days only
  python scripts/import_cowork_sessions.py --days 7

  # Force re-import every session (clears the state file first)
  python scripts/import_cowork_sessions.py --reset

  # Override the default scan directories
  python scripts/import_cowork_sessions.py --sessions-dir ~/.claude/projects "~/Library/Application Support/Claude/local-agent-mode-sessions"
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    import httpx
except ImportError:
    print("ERROR: install httpx:  uv pip install httpx", file=sys.stderr)
    sys.exit(1)

# ── Constants ──────────────────────────────────────────────────────────────────

SCRIPT_DIR   = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
STATE_FILE   = PROJECT_ROOT / "data" / "cowork_imported.json"
GATEWAY_URL  = os.environ.get("GATEWAY_URL", "http://localhost:9000")
BATCH_SIZE   = 20
POLITE_DELAY = 0.1   # seconds between batch POSTs
DEFAULT_SCOPE = "global:work"

# ── Session-group → scope map ──────────────────────────────────────────────────
# Cowork local-agent-mode sessions use UUIDs in their paths with no project name.
# Map the stable group UUID (first path component after local-agent-mode-sessions/)
# to the correct memory scope.  Add a new entry whenever you start a Cowork
# workspace for a new project.
#
# Find the group UUID: look at the path of any session JSONL under
#   ~/Library/Application Support/Claude/local-agent-mode-sessions/<GROUP-UUID>/...
# or run:
#   python3 scripts/import_cowork_sessions.py --dry-run 2>&1 | head -30
# and note the encoded parent path; the first UUID segment is the group UUID.

SESSION_GROUP_SCOPE_MAP: dict[str, str] = {
    "716e3341-901f-4a09-a16e-5fe638bd1709": "project:crk_fyers",
}

_GROUP_UUID_RE = re.compile(r"local-agent-mode-sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/")

# ── Scope detection ────────────────────────────────────────────────────────────

def _scope_from_session_path(path: Path) -> str:
    """
    Infer the memory scope from a Cowork session file's location.

    Detection order:
    1. Session group UUID map (SESSION_GROUP_SCOPE_MAP) — for Cowork
       local-agent-mode-sessions workspaces where the project name is not
       encoded in the path.
    2. Encoded parent directory — ~/.claude/projects/ sessions encode the
       project path as '-Users-ramakrishna-Developer-<project>'.

    Returns 'project:<name>' when a project is detected, else 'global:work'.
    """
    path_str = str(path)

    # 1. Session group UUID map
    m = _GROUP_UUID_RE.search(path_str)
    if m:
        group_uuid = m.group(1)
        if group_uuid in SESSION_GROUP_SCOPE_MAP:
            return SESSION_GROUP_SCOPE_MAP[group_uuid]

    # 2. Encoded parent path — ~/.claude/projects/ style
    parent = path.parent.name   # e.g. "-Users-ramakrishna-Developer-aimkgg"
    if parent.startswith("-Users-") or parent.startswith("-home-"):
        marker = "-Developer-"
        if marker in parent:
            after_dev = parent.split(marker, 1)[1]
            project_name = after_dev.split("-")[0]
            if project_name:
                return f"project:{project_name}"

    return DEFAULT_SCOPE


# ── State helpers ──────────────────────────────────────────────────────────────

def load_state() -> set[str]:
    """Return set of already-imported session IDs."""
    if STATE_FILE.exists():
        try:
            return set(json.loads(STATE_FILE.read_text()))
        except Exception:
            pass
    return set()


def save_state(imported: set[str]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(sorted(imported), indent=2))


# ── JSONL parser ───────────────────────────────────────────────────────────────

def _extract_text(content) -> str:
    """
    Extract plain text from a message content field.
    content may be:
      - a plain string  (user messages)
      - a list of block dicts with {"type": "text", "text": "..."}  (assistant)
    """
    if not content:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text", "").strip()
                if t:
                    parts.append(t)
        return "\n\n".join(parts).strip()
    return str(content).strip()


def _is_tool_noise(text: str) -> bool:
    """
    Return True for internal Cowork tool-call/observer messages that are
    not real conversation turns and should not be ingested.
    These appear as both assistant messages (XML wrappers at the very start,
    e.g. <observed_from_primary_session>, tool result blocks) and as
    background-observer user messages, which instead open with a "Hello
    memory agent, you are continuing to observe..." preamble sentence
    before the <observed_from_primary_session> wrapper — so that marker is
    checked for containment near the start, not just as a strict prefix.
    Also covers the "--- MODE SWITCH: PROGRESS SUMMARY ---" checkpoint
    messages Cowork injects to request an internal progress recap — these
    are bookkeeping prompts, not something the user typed.
    Also covers claude-mem's "Condense the tool payload below..." summarizer
    calls, which Cowork logs as standalone sessions.
    """
    if not text:
        return True
    stripped = text.lstrip()
    if (
        stripped.startswith("<observed_from_primary_session>")
        or stripped.startswith("<tool_result")
        or stripped.startswith("<function_results>")
        or stripped.startswith("<system-reminder>")
        or stripped.startswith("--- MODE SWITCH: PROGRESS SUMMARY ---")
        or stripped.startswith("Condense the tool payload below to under")
    ):
        return True
    return "<observed_from_primary_session>" in stripped[:500]


def parse_jsonl(path: Path) -> dict:
    """
    Parse a Cowork session JSONL file into a dict with keys:
      session_id, title, timestamp, turns: [{prompt, response, timestamp}]
    Returns None if the file is unreadable or has no turns.
    """
    session_id = path.stem          # filename without .jsonl
    title      = ""
    timestamp  = None
    messages   = []                 # list of (role, text, ts)

    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                t = obj.get("type", "")

                # Session title
                if t == "ai-title" and not title:
                    title = obj.get("aiTitle", "").strip()

                # User turn
                elif t == "user":
                    content = obj.get("message", {}).get("content", "")
                    text = _extract_text(content)
                    ts   = obj.get("timestamp", "")
                    if text and not _is_tool_noise(text):
                        messages.append(("user", text, ts))
                        if timestamp is None:
                            timestamp = ts

                # Assistant turn
                elif t == "assistant":
                    content = obj.get("message", {}).get("content", [])
                    text = _extract_text(content)
                    ts   = obj.get("timestamp", "")
                    if text and not _is_tool_noise(text):
                        messages.append(("assistant", text, ts))

    except Exception as exc:
        print(f"  WARNING: could not read {path.name}: {exc}", file=sys.stderr)
        return None

    # Pair consecutive user → assistant messages into turns
    turns = []
    i = 0
    while i < len(messages):
        role, text, ts = messages[i]
        if role == "user":
            # find next assistant reply
            j = i + 1
            while j < len(messages) and messages[j][0] != "assistant":
                j += 1
            if j < len(messages):
                _, response, _ = messages[j]
                turns.append({
                    "prompt":    text,
                    "response":  response,
                    "timestamp": ts or (timestamp or datetime.now(timezone.utc).isoformat()),
                })
                i = j + 1
            else:
                i += 1
        else:
            i += 1

    if not turns:
        return None

    return {
        "session_id": session_id,
        "title":      title or session_id[:8],
        "timestamp":  timestamp or datetime.now(timezone.utc).isoformat(),
        "turns":      turns,
    }


# ── Session discovery ──────────────────────────────────────────────────────────

def find_jsonl_files(sessions_dirs: list[Path], since: datetime | None) -> list[Path]:
    """Return all *.jsonl files under each sessions_dir, optionally filtered by mtime.
    Excludes Cowork working-file subdirectories (outputs/, uploads/)."""
    EXCLUDED_PARTS = {"outputs", "uploads"}
    seen_stems: set[str] = set()
    files = []
    for sessions_dir in sessions_dirs:
        if not sessions_dir.exists():
            continue
        for p in sessions_dir.rglob("*.jsonl"):
            # Skip working-file directories that Cowork writes during sessions
            if any(part in EXCLUDED_PARTS for part in p.parts):
                continue
            # Deduplicate by stem in case both dirs somehow have the same session
            if p.stem in seen_stems:
                continue
            seen_stems.add(p.stem)
            if since is not None:
                mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
                if mtime < since:
                    continue
            files.append(p)
    # Sort oldest → newest so state is updated in chronological order
    files.sort(key=lambda p: p.stat().st_mtime)
    return files


# ── Gateway POST ───────────────────────────────────────────────────────────────

def post_batch(client: httpx.Client, turns: list[dict], scope: str, dry_run: bool) -> int:
    """POST a batch of turns to /ingest. Returns number successfully sent."""
    if dry_run:
        return len(turns)

    try:
        resp = client.post(
            f"{GATEWAY_URL}/ingest",
            json={"source_app": "cowork", "scope": scope, "events": turns},
            timeout=300,
        )
        resp.raise_for_status()
        return len(turns)
    except httpx.HTTPStatusError as exc:
        print(f"  ERROR: gateway returned {exc.response.status_code}: {exc.response.text[:200]}",
              file=sys.stderr)
        return 0
    except Exception as exc:
        print(f"  ERROR: {exc}", file=sys.stderr)
        return 0


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        prog            = "import_cowork_sessions",
        description     = "Import Cowork session history into the aimkgg memory gateway.",
        formatter_class = argparse.RawDescriptionHelpFormatter,
        epilog          = __doc__,
    )
    parser.add_argument(
        "--sessions-dir", type=Path, nargs="+",
        default=[
            Path.home() / ".claude" / "projects",
            Path.home() / "Library" / "Application Support" / "Claude" / "local-agent-mode-sessions",
        ],
        help=(
            "One or more directories to scan for Cowork JSONL session files. "
            "Default: ~/.claude/projects  AND  "
            "~/Library/Application Support/Claude/local-agent-mode-sessions"
        ),
    )
    parser.add_argument(
        "--scope", default=DEFAULT_SCOPE,
        help=f"Memory scope (default: {DEFAULT_SCOPE})",
    )
    parser.add_argument(
        "--days", type=int, default=0,
        help="Only process sessions modified in the last N days (0 = all, default: 0)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Parse and preview turns without sending to the gateway",
    )
    parser.add_argument(
        "--reset", action="store_true",
        help="Clear the imported-sessions state file and re-import everything",
    )
    parser.add_argument(
        "--gateway", default=GATEWAY_URL,
        help=f"Gateway base URL (default: {GATEWAY_URL})",
    )
    args = parser.parse_args()

    # Normalise --sessions-dir: always a list of expanded Paths (skip missing ones)
    sessions_dirs = [p.expanduser() for p in args.sessions_dir]
    existing_dirs = [p for p in sessions_dirs if p.exists()]
    if not existing_dirs:
        print(f"ERROR: none of the sessions directories exist: {sessions_dirs}", file=sys.stderr)
        sys.exit(1)
    for p in sessions_dirs:
        if not p.exists():
            print(f"  WARNING: sessions directory not found (skipping): {p}", file=sys.stderr)

    # ── State ──────────────────────────────────────────────────────────────────
    if args.reset:
        if STATE_FILE.exists():
            STATE_FILE.unlink()
            print(f"  Cleared state file: {STATE_FILE}")
    imported = load_state()

    # ── Discover files ─────────────────────────────────────────────────────────
    since = (datetime.now(timezone.utc) - timedelta(days=args.days)) if args.days else None
    all_files = find_jsonl_files(existing_dirs, since)
    new_files  = [f for f in all_files if f.stem not in imported]

    print(f"Sessions directories: {', '.join(str(p) for p in existing_dirs)}")
    print(f"Total JSONL files  : {len(all_files)}")
    print(f"Already imported   : {len(imported)}")
    print(f"New to process     : {len(new_files)}")
    if args.dry_run:
        print("(DRY RUN — nothing will be sent)")
    print()

    if not new_files:
        print("Nothing new to import.")
        return

    # ── Process ────────────────────────────────────────────────────────────────
    total_turns  = 0
    total_sent   = 0
    skipped      = 0

    with httpx.Client() as client:
        batch: list[dict] = []

        def flush(force: bool = False):
            nonlocal total_sent
            if not batch:
                return
            if force or len(batch) >= BATCH_SIZE:
                sent = post_batch(client, batch, args.scope, args.dry_run)
                total_sent += sent
                batch.clear()
                if not args.dry_run:
                    time.sleep(POLITE_DELAY)

        for idx, path in enumerate(new_files, 1):
            session = parse_jsonl(path)

            if session is None:
                skipped += 1
                imported.add(path.stem)   # mark so we don't retry barren files
                continue

            n_turns = len(session["turns"])
            title   = session["title"]

            # Detect per-session scope from the project path.
            # --scope arg overrides auto-detection (useful for one-off imports).
            scope = (
                args.scope
                if args.scope != DEFAULT_SCOPE   # user explicitly overrode
                else _scope_from_session_path(path)
            )

            print(f"  [{idx}/{len(new_files)}] {title[:50]:<50}  {n_turns} turn(s)  scope={scope}")

            tags = [
                "cowork-session",
                f"title:{title[:60]}",
            ]

            for turn in session["turns"]:
                batch.append({
                    "prompt":      turn["prompt"],
                    "response":    turn["response"],
                    "timestamp":   turn["timestamp"],
                    "session_id":  session["session_id"],
                    "scope":       scope,
                    "tags":        tags,
                })
                total_turns += 1
                flush()

            # Mark session as imported regardless of individual turn success
            imported.add(session["session_id"])
            if not args.dry_run:
                save_state(imported)   # persist after each session

        flush(force=True)

    # ── Summary ────────────────────────────────────────────────────────────────
    print()
    if args.dry_run:
        print(f"✓  DRY RUN — would have sent {total_turns} turns from {len(new_files) - skipped} session(s)")
    else:
        print(f"✓  Imported {total_sent} turns from {len(new_files) - skipped} session(s)")
        if skipped:
            print(f"   Skipped  {skipped} session(s) with no extractable turns")
        print()
        print("   Extraction worker will process them within 30 s.")
        print("   Check progress:")
        print("     python3 -c \"import sqlite3; c=sqlite3.connect('data/sqlite/transcripts.db'); "
              "r=dict(c.execute('SELECT extracted,COUNT(*) FROM events GROUP BY extracted').fetchall()); "
              "print(f'pending={r.get(0,0)}  extracted={r.get(1,0)}')\"")


if __name__ == "__main__":
    main()
