#!/usr/bin/env python3
"""
import_chatgpt_export.py
────────────────────────
Import conversations from an OpenAI ChatGPT data export into the AI Memory Gateway.

HOW TO GET YOUR EXPORT
  1. Go to chat.openai.com
  2. Click your profile → Settings → Data controls → Export data
  3. OpenAI emails you a link within a few minutes
  4. Download the ZIP and pass it to this script

USAGE
  python scripts/import_chatgpt_export.py --zip ~/Downloads/chatgpt-export.zip
  python scripts/import_chatgpt_export.py --zip ~/Downloads/chatgpt-export.zip --dry-run
  python scripts/import_chatgpt_export.py --zip ~/Downloads/chatgpt-export.zip --reset

  # Re-run safely any time you get a new export — already-imported conversations are skipped.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx

# ── Config ────────────────────────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).parent
PROJECT_ROOT = SCRIPT_DIR.parent
STATE_FILE = PROJECT_ROOT / "data" / "chatgpt_imported.json"
GATEWAY_URL = os.environ.get("AIMKGG_GATEWAY", "http://localhost:9000")
BATCH_SIZE = 20   # turns per POST


# ── State (deduplication) ─────────────────────────────────────────────────────

def load_state() -> set[str]:
    """Return set of already-imported conversation IDs."""
    if STATE_FILE.exists():
        try:
            return set(json.loads(STATE_FILE.read_text()))
        except Exception:
            pass
    return set()


def save_state(imported: set[str]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(sorted(imported), indent=2))


# ── ChatGPT export parsing ────────────────────────────────────────────────────

def extract_text(parts: list) -> str:
    """Flatten content parts to a plain string."""
    texts = []
    for part in parts:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            # Multimodal parts: {content_type: "image_asset_pointer", ...} — skip
            # Text parts: {content_type: "text", text: "..."}
            if part.get("content_type") == "text" and part.get("text"):
                texts.append(part["text"])
    return "\n".join(t for t in texts if t.strip())


def parse_conversation(conv: dict) -> list[dict]:
    """
    Extract ordered (prompt, response) pairs from a conversation's message tree.
    Returns a list of RawTurn dicts ready for the gateway.
    """
    mapping = conv.get("mapping", {})
    if not mapping:
        return []

    # Build message list in tree order (parent → children)
    # Find root node (no parent or parent is None)
    nodes = list(mapping.values())

    # Build a lookup and reconstruct linear order via BFS from root
    node_by_id = {n["id"]: n for n in nodes if n.get("id")}
    root_ids = [n["id"] for n in nodes if not n.get("parent") or n.get("parent") not in node_by_id]

    ordered_messages = []
    queue = list(root_ids)
    visited = set()
    while queue:
        nid = queue.pop(0)
        if nid in visited:
            continue
        visited.add(nid)
        node = node_by_id.get(nid)
        if not node:
            continue
        msg = node.get("message")
        if msg:
            ordered_messages.append(msg)
        # Follow first child (linear conversations) or all children
        for child_id in node.get("children", []):
            if child_id not in visited:
                queue.append(child_id)

    # Pair up user → assistant turns
    turns = []
    session_id = conv.get("id", "unknown")
    conv_title = conv.get("title", "Untitled")

    i = 0
    while i < len(ordered_messages):
        msg = ordered_messages[i]
        role = msg.get("author", {}).get("role", "")
        content = msg.get("content", {})
        parts = content.get("parts", []) if isinstance(content, dict) else []
        text = extract_text(parts)

        if role == "user" and text:
            # Look for the next assistant message
            j = i + 1
            response_text = ""
            while j < len(ordered_messages):
                next_msg = ordered_messages[j]
                next_role = next_msg.get("author", {}).get("role", "")
                next_parts = next_msg.get("content", {}).get("parts", []) if isinstance(next_msg.get("content"), dict) else []
                next_text = extract_text(next_parts)
                if next_role == "assistant" and next_text:
                    response_text = next_text
                    i = j  # skip to after the assistant turn
                    break
                elif next_role == "user":
                    break  # orphaned user message, stop looking
                j += 1

            if response_text:
                # Timestamp
                ts = msg.get("create_time")
                if ts:
                    dt = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                else:
                    dt = datetime.now(timezone.utc).isoformat()

                turns.append({
                    "prompt": text,
                    "response": response_text,
                    "session_id": session_id,
                    "metadata": {
                        "title": conv_title,
                        "timestamp": dt,
                        "source": "chatgpt-export",
                    },
                })
        i += 1

    return turns


# ── Gateway posting ────────────────────────────────────────────────────────────

def post_turns(turns: list[dict], scope: str, dry_run: bool) -> int:
    if not turns:
        return 0
    if dry_run:
        print(f"    [dry-run] would POST {len(turns)} turn(s)")
        return len(turns)

    payload = {
        "source_app": "chatgpt",
        "scope": scope,
        "events": turns,
    }
    try:
        resp = httpx.post(f"{GATEWAY_URL}/ingest", json=payload, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        return data.get("accepted", len(turns))
    except httpx.HTTPStatusError as e:
        print(f"    ERROR {e.response.status_code}: {e.response.text[:200]}", file=sys.stderr)
        return 0
    except Exception as e:
        print(f"    ERROR: {e}", file=sys.stderr)
        return 0


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Import ChatGPT export into AI Memory Gateway")
    parser.add_argument("--zip", required=True, help="Path to the ChatGPT export ZIP file")
    parser.add_argument("--scope", default="global:work", help="Memory scope (default: global:work)")
    parser.add_argument("--dry-run", action="store_true", help="Parse but do not POST to gateway")
    parser.add_argument("--reset", action="store_true", help="Clear state and re-import everything")
    args = parser.parse_args()

    zip_path = Path(args.zip).expanduser()
    if not zip_path.exists():
        print(f"ERROR: ZIP not found: {zip_path}", file=sys.stderr)
        sys.exit(1)

    if args.reset and not args.dry_run:
        STATE_FILE.unlink(missing_ok=True)
        print("State cleared — re-importing all conversations.")

    imported_ids = load_state() if not args.reset else set()

    # Read conversations.json from ZIP
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            conv_file = next((n for n in names if n.endswith("conversations.json")), None)
            if not conv_file:
                print(f"ERROR: conversations.json not found in ZIP. Contents: {names[:10]}", file=sys.stderr)
                sys.exit(1)
            conversations = json.loads(zf.read(conv_file))
    except Exception as e:
        print(f"ERROR reading ZIP: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"Found {len(conversations)} conversation(s) in export.")

    total_turns = 0
    new_convs = 0
    skipped = 0

    for conv in conversations:
        conv_id = conv.get("id", "")
        title = conv.get("title", "Untitled")[:60]

        if conv_id in imported_ids:
            skipped += 1
            continue

        turns = parse_conversation(conv)
        if not turns:
            skipped += 1
            imported_ids.add(conv_id)
            continue

        print(f"  [{new_convs + 1}] '{title}' — {len(turns)} turn(s)")

        # Post in batches
        accepted = 0
        for i in range(0, len(turns), BATCH_SIZE):
            batch = turns[i:i + BATCH_SIZE]
            accepted += post_turns(batch, args.scope, args.dry_run)

        total_turns += accepted
        new_convs += 1
        if not args.dry_run:
            imported_ids.add(conv_id)

    if not args.dry_run:
        save_state(imported_ids)

    print()
    print(f"✓  Done.")
    print(f"   New conversations imported : {new_convs}")
    print(f"   Total turns accepted       : {total_turns}")
    print(f"   Already imported (skipped) : {skipped}")
    print()
    print("   Re-run any time with a new export — duplicates are skipped automatically.")


if __name__ == "__main__":
    main()
