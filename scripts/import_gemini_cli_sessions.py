#!/usr/bin/env python3
"""
import_gemini_cli_sessions.py
─────────────────────────────
Ingest Gemini CLI session transcripts into the aimkgg memory gateway.
Traverses ~/.gemini/tmp/ recursively, finds session-*.jsonl files, parses
user/model turns, and POSTs them to the /ingest endpoint.

State tracking
──────────────
Already-imported session IDs are recorded in data/gemini_cli_imported.json so
each session is processed exactly once across repeated runs.

Usage
─────
  # Dry run — show what would be imported without sending anything
  python scripts/import_gemini_cli_sessions.py --dry-run

  # Import all new sessions
  python scripts/import_gemini_cli_sessions.py

  # Force re-import every session
  python scripts/import_gemini_cli_sessions.py --reset
"""

from __future__ import annotations

import argparse
import json
import os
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
STATE_FILE   = PROJECT_ROOT / "data" / "gemini_cli_imported.json"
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

def parse_session_jsonl(path: Path) -> dict | None:
    """
    Parse a Gemini CLI session-*.jsonl file into a structured session dict.
    Returns None if file is unreadable or has no turns.
    """
    session_id = None
    turns = []
    
    current_prompt = None
    current_timestamp = None

    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            lines = iter(fh)
            
            # Line 1 should be the session header
            try:
                first_line = next(lines).strip()
                if not first_line:
                    return None
                header = json.loads(first_line)
                
                # Verify header contains session details
                if "sessionId" in header:
                    session_id = header["sessionId"]
                    # If this is not a main session (e.g. subagent), ignore it
                    if header.get("kind") != "main":
                        return None
                else:
                    return None
            except (StopIteration, json.JSONDecodeError):
                return None

            for raw in lines:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                # Skip meta commands or updates
                if "$set" in obj:
                    continue

                t = obj.get("type")
                
                if t == "user":
                    # Extract prompt text
                    blocks = obj.get("content", [])
                    prompt_parts = []
                    for b in blocks:
                        if isinstance(b, dict) and "text" in b:
                            text = b["text"].strip()
                            if text == "System: Please continue." or text.startswith("System:"):
                                continue
                            prompt_parts.append(text)
                    prompt_text = "\n\n".join(prompt_parts).strip()
                    
                    if prompt_text:
                        current_prompt = prompt_text
                        current_timestamp = obj.get("timestamp")
                        
                elif t == "gemini":
                    response_text = obj.get("content", "").strip()
                    if current_prompt and response_text:
                        turns.append({
                            "prompt": current_prompt,
                            "response": response_text,
                            "timestamp": current_timestamp or obj.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                        })
                        # Reset prompt so we pair strictly user -> assistant
                        current_prompt = None
                        current_timestamp = None

    except Exception as exc:
        print(f"  WARNING: could not parse {path}: {exc}", file=sys.stderr)
        return None

    if not session_id or not turns:
        return None

    # Get the project name from the file path
    # Path is: .../tmp/<project-name>/chats/session-*.jsonl
    project_name = path.parents[1].name

    return {
        "session_id": session_id,
        "project": project_name,
        "timestamp": turns[0]["timestamp"] if turns else datetime.now(timezone.utc).isoformat(),
        "turns": turns,
    }


# ── Session discovery ──────────────────────────────────────────────────────────

def find_session_files(tmp_dir: Path, since: datetime | None) -> list[Path]:
    """Find all session-*.jsonl files under tmp_dir, sorted chronologically by mtime."""
    files = []
    # Search for files named session-*.jsonl under any project subdirectories
    for p in tmp_dir.glob("**/chats/session-*.jsonl"):
        if since is not None:
            mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            if mtime < since:
                continue
        files.append(p)
    # Sort oldest -> newest by file modification time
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
            json={"source_app": "gemini-cli", "scope": scope, "events": turns},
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
        prog            = "import_gemini_cli_sessions",
        description     = "Import Gemini CLI session history into the memory gateway.",
        formatter_class = argparse.RawDescriptionHelpFormatter,
        epilog          = __doc__,
    )
    parser.add_argument(
        "--sessions-dir", type=Path,
        default=Path.home() / ".gemini" / "tmp",
        help="Directory containing Gemini CLI tmp folder (default: ~/.gemini/tmp)",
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

    sessions_dir = args.sessions_dir.expanduser()
    if not sessions_dir.exists():
        print(f"ERROR: sessions directory not found: {sessions_dir}", file=sys.stderr)
        sys.exit(1)

    # ── State ──────────────────────────────────────────────────────────────────
    if args.reset:
        if STATE_FILE.exists():
            STATE_FILE.unlink()
            print(f"  Cleared state file: {STATE_FILE}")
    imported = load_state()

    # ── Discover files ─────────────────────────────────────────────────────────
    since = (datetime.now(timezone.utc) - timedelta(days=args.days)) if args.days else None
    all_files = find_session_files(sessions_dir, since)
    
    # Pre-parse headers to map stem to session ID since filename matches stem but it's best to be safe
    new_files = []
    for f in all_files:
        # We can extract the session ID from the filename or the first line. 
        # Using filename stem (which has the hash) as the stem identifier in cache
        if f.stem not in imported:
            new_files.append(f)

    print(f"Sessions directory : {sessions_dir}")
    print(f"Total session files: {len(all_files)}")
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
            session = parse_session_jsonl(path)

            if session is None:
                skipped += 1
                imported.add(path.stem)   # mark so we don't retry barren files
                continue

            n_turns = len(session["turns"])
            project = session["project"]
            print(f"  [{idx}/{len(new_files)}] {session['session_id'][:8]}... ({project})  {n_turns} turn(s)")

            tags = [
                "gemini-cli-session",
                f"project:{project}",
                f"session_id:{session['session_id']}",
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
            imported.add(path.stem)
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
