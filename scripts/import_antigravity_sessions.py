#!/usr/bin/env python3
"""
import_antigravity_sessions.py
──────────────────────────────
Ingest Google Antigravity session transcripts into the aimkgg memory gateway.
Traverses primary, backup, and IDE brain directories, parses JSONL transcript files,
de-duplicates by conversation ID, and POSTs user/assistant turns to /ingest.

State tracking & Deduplication
──────────────────────────────
1. Scans ~/.gemini/antigravity/brain/, ~/.gemini/antigravity-backup/brain/,
   and ~/.gemini/antigravity-ide/brain/.
2. Unique conversation IDs (UUIDs) are de-duplicated during directory traversal
   (preferring primary active path over backup and IDE paths).
3. Already-imported session IDs are recorded in data/antigravity_imported.json so
   each session is processed exactly once across repeated runs.

Usage
─────
  # Dry run — show what would be imported without sending anything
  python scripts/import_antigravity_sessions.py --dry-run

  # Import all new sessions
  python scripts/import_antigravity_sessions.py

  # Force re-import every session
  python scripts/import_antigravity_sessions.py --reset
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
STATE_FILE   = PROJECT_ROOT / "data" / "antigravity_imported.json"
GATEWAY_URL  = os.environ.get("GATEWAY_URL", "http://localhost:9000")
BATCH_SIZE   = 20
POLITE_DELAY = 0.1   # seconds between batch POSTs
DEFAULT_SCOPE = "global:work"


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

def clean_prompt(text: str) -> str:
    """Clean prompt of XML <USER_REQUEST> wrappers and meta blocks."""
    if not text:
        return ""
    # Extract only content between USER_REQUEST tags if present
    match = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return text.strip()


def parse_transcript_jsonl(path: Path) -> dict | None:
    """
    Parse an Antigravity transcript.jsonl file into a structured session dict.
    Returns None if file is unreadable or contains no turns.
    """
    # The folder structure is: .../brain/<conversation-id>/.system_generated/logs/transcript.jsonl
    # So conversation-id is 3 levels up from the transcript.jsonl file
    session_id = path.parents[2].name  
    turns = []
    
    current_prompt = None
    current_response_parts = []
    current_timestamp = None

    def save_current_turn():
        nonlocal current_prompt, current_response_parts, current_timestamp
        if current_prompt and current_response_parts:
            response_text = "\n\n".join(current_response_parts).strip()
            if response_text:
                turns.append({
                    "prompt": current_prompt,
                    "response": response_text,
                    "timestamp": current_timestamp or datetime.now(timezone.utc).isoformat(),
                })
        # Reset
        current_prompt = None
        current_response_parts = []
        current_timestamp = None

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
                src = obj.get("source", "")

                # User input turn boundary
                if t == "USER_INPUT" or (src == "USER_EXPLICIT" and t == "USER_INPUT"):
                    # Save any turn in progress before starting new one
                    save_current_turn()

                    content = obj.get("content", "")
                    cleaned = clean_prompt(content)
                    if cleaned:
                        current_prompt = cleaned
                        current_timestamp = obj.get("created_at") or obj.get("timestamp")

                # Assistant thought or reply segment
                elif t == "PLANNER_RESPONSE" and src == "MODEL":
                    content = obj.get("content", "")
                    if content and content.strip():
                        current_response_parts.append(content.strip())

        # Save last turn at the end of the file
        save_current_turn()

    except Exception as exc:
        print(f"  WARNING: could not parse {path}: {exc}", file=sys.stderr)
        return None

    if not turns:
        return None

    return {
        "session_id": session_id,
        "title": session_id[:8],
        "timestamp": turns[0]["timestamp"] if turns else datetime.now(timezone.utc).isoformat(),
        "turns": turns,
    }


# ── Session discovery ──────────────────────────────────────────────────────────

def find_transcript_files(dirs: list[Path], since: datetime | None) -> list[tuple[str, Path]]:
    """
    Find all transcript.jsonl files under a list of directories.
    De-duplicates conversation IDs across directories, prioritizing earlier directories.
    Returns list of (conversation_id, path), sorted chronologically by mtime.
    """
    seen_ids = set()
    collected = []

    for d in dirs:
        expanded = d.expanduser()
        if not expanded.exists():
            continue
            
        print(f"Scanning directory: {expanded}")
        # Match brain/<conversation-id>/.system_generated/logs/transcript.jsonl
        for p in expanded.glob("**/transcript.jsonl"):
            # The conversation ID is the folder name 3 levels up
            convo_id = p.parents[2].name
            
            if convo_id in seen_ids:
                continue
                
            if since is not None:
                mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
                if mtime < since:
                    continue
                    
            seen_ids.add(convo_id)
            collected.append((convo_id, p))

    # Sort oldest -> newest by file modification time
    collected.sort(key=lambda item: item[1].stat().st_mtime)
    return collected


# ── Gateway POST ───────────────────────────────────────────────────────────────

def post_batch(client: httpx.Client, turns: list[dict], scope: str, dry_run: bool) -> int:
    """POST a batch of turns to /ingest. Returns number successfully sent."""
    if dry_run:
        return len(turns)

    try:
        resp = client.post(
            f"{GATEWAY_URL}/ingest",
            json={"source_app": "antigravity", "scope": scope, "events": turns},
            timeout=30,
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
        prog            = "import_antigravity_sessions",
        description     = "Import Google Antigravity session history into the memory gateway.",
        formatter_class = argparse.RawDescriptionHelpFormatter,
        epilog          = __doc__,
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

    # Search paths in priority order (prefer primary, fall back to backups if unique)
    search_dirs = [
        Path.home() / ".gemini" / "antigravity" / "brain",
        Path.home() / ".gemini" / "antigravity-backup" / "brain",
        Path.home() / ".gemini" / "antigravity-ide" / "brain",
    ]

    # ── State ──────────────────────────────────────────────────────────────────
    if args.reset:
        if STATE_FILE.exists():
            STATE_FILE.unlink()
            print(f"  Cleared state file: {STATE_FILE}")
    imported = load_state()

    # ── Discover files ─────────────────────────────────────────────────────────
    since = (datetime.now(timezone.utc) - timedelta(days=args.days)) if args.days else None
    all_files = find_transcript_files(search_dirs, since)
    new_files  = [item for item in all_files if item[0] not in imported]

    print()
    print(f"Total unique sessions found : {len(all_files)}")
    print(f"Already imported            : {len(imported)}")
    print(f"New to process              : {len(new_files)}")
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

        for idx, (convo_id, path) in enumerate(new_files, 1):
            session = parse_transcript_jsonl(path)

            if session is None:
                skipped += 1
                imported.add(convo_id)   # mark so we don't retry barren files
                continue

            n_turns = len(session["turns"])
            print(f"  [{idx}/{len(new_files)}] {convo_id[:8]}... ({path.parts[4]})  {n_turns} turn(s)")

            tags = [
                "antigravity-session",
                f"conversation_id:{convo_id}",
            ]

            for turn in session["turns"]:
                batch.append({
                    "prompt":      turn["prompt"],
                    "response":    turn["response"],
                    "timestamp":   turn["timestamp"],
                    "session_id":  session["session_id"],
                    "scope":       args.scope,
                    "tags":        tags,
                })
                total_turns += 1
                flush()

            # Mark session as imported
            imported.add(convo_id)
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


if __name__ == "__main__":
    main()
