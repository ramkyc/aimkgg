#!/usr/bin/env python3
"""
import_transcripts.py
────────────────────
Batch-import historical conversation transcripts into the aimkgg memory gateway.
Events are written to SQLite and picked up by the async extraction worker, which
writes entities, facts, and episodes to the Neo4j knowledge graph.

Supported sources
─────────────────
  claude-json      Claude.ai conversation export (conversations.json)
                   How to export: claude.ai → Settings → Export data → Download
                   Pairs each human/assistant message sequence into turns.

  claude-memories  Claude.ai built-in memory export (memories.json).
                   Ingests each memory blob as a first-class episode so the
                   knowledge graph knows your background from day one.

  text             Plain-text transcript file(s) using USER:/ASSISTANT: markers
                   (or Human:/Assistant:, human:/assistant:)

  requeue          Re-queue SQLite events with extracted=0 for re-processing.
                   Useful after the graph is reset or extraction bugs are fixed.
                   No --file needed.

Usage
─────
  # Import a Claude.ai export (zip extracts to a folder — point at the file inside)
  python scripts/import_transcripts.py \\
      --source claude-json \\
      --file ~/Downloads/conversations/conversations.json \\
      --scope global:work

  # Import Claude's built-in memory (memories.json from the same export zip)
  python scripts/import_transcripts.py \\
      --source claude-memories \\
      --file ~/Downloads/conversations/memories.json \\
      --scope global:work

  # Import a folder of Claude exports
  python scripts/import_transcripts.py \\
      --source claude-json \\
      --file ~/Downloads/claude_export/ \\
      --scope global:work

  # Import plain-text transcripts
  python scripts/import_transcripts.py \\
      --source text \\
      --file ~/notes/ai-chat.txt \\
      --scope global:personal

  # Re-queue unprocessed events from SQLite
  python scripts/import_transcripts.py \\
      --source requeue \\
      --db-path data/sqlite/transcripts.db

  # Dry-run (preview without sending)
  python scripts/import_transcripts.py \\
      --source claude-json \\
      --file ~/Downloads/conversations.json \\
      --dry-run
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]

try:
    import httpx
except ImportError:
    print("ERROR: httpx not installed. Run: uv pip install httpx", file=sys.stderr)
    sys.exit(1)

# ── Config ─────────────────────────────────────────────────────────────────────

DEFAULT_GATEWAY = "http://localhost:9000"
DEFAULT_SCOPE   = "global:work"
DEFAULT_BATCH   = 20   # turns per /ingest call (larger = fewer HTTP calls)

_SCOPES_YAML = Path(__file__).parents[1] / "config" / "scopes.yaml"
_SCOPES_LOCAL_YAML = _SCOPES_YAML.with_name("scopes.local.yaml")  # git-ignored


def load_space_scope_map() -> tuple[dict[str, str], str]:
    """
    Load the perplexity_space_scopes mapping from config/scopes.yaml, with
    entries from config/scopes.local.yaml (if present) overriding it.

    Returns:
        (space_name → scope dict,  default_scope_string)

    Falls back gracefully if yaml is unavailable or the config key is absent.
    A broken local file raises: ignoring it could file private Spaces under
    the default scope.
    """
    if yaml is None or not _SCOPES_YAML.exists():
        return {}, DEFAULT_SCOPE
    try:
        with open(_SCOPES_YAML) as f:
            cfg = yaml.safe_load(f) or {}
        pplx = cfg.get("perplexity_space_scopes") or {}
        spaces, default = pplx.get("spaces") or {}, pplx.get("default_scope", DEFAULT_SCOPE)
    except Exception as exc:
        print(f"  WARNING: could not load space→scope config ({exc}); using {DEFAULT_SCOPE!r}",
              file=sys.stderr)
        spaces, default = {}, DEFAULT_SCOPE

    if _SCOPES_LOCAL_YAML.exists():
        with open(_SCOPES_LOCAL_YAML) as f:
            local = (yaml.safe_load(f) or {}).get("perplexity_space_scopes") or {}
        spaces = {**spaces, **(local.get("spaces") or {})}
        default = local.get("default_scope", default)
    return spaces, default


# ── Turn dataclass ─────────────────────────────────────────────────────────────

@dataclass
class Turn:
    prompt:     str
    response:   str
    timestamp:  str  = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    session_id: str  = field(default_factory=lambda: str(uuid.uuid4()))
    tags:       list[str] = field(default_factory=lambda: ["batch-import"])

    def to_dict(self) -> dict:
        return {
            "prompt":     self.prompt.strip(),
            "response":   self.response.strip(),
            "timestamp":  self.timestamp,
            "session_id": self.session_id,
            "tags":       self.tags,
        }


# ── Claude JSON parser ─────────────────────────────────────────────────────────

def parse_claude_json(path: Path) -> Iterator[tuple[str, list[Turn]]]:
    """
    Yield (conversation_name, [Turn, …]) for each conversation in a
    Claude.ai export JSON file (conversations.json).

    The export format is a JSON array of conversation objects:
      { "uuid": "…", "name": "…", "chat_messages": [ { "sender": "human"|"assistant", … } ] }
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    conversations = raw if isinstance(raw, list) else [raw]

    for convo in conversations:
        name       = (convo.get("name") or convo.get("uuid") or "unnamed")[:80]
        session_id = convo.get("uuid") or str(uuid.uuid4())
        messages   = convo.get("chat_messages", [])
        turns: list[Turn] = []

        i = 0
        while i < len(messages):
            msg    = messages[i]
            sender = (msg.get("sender") or "").lower()

            if sender == "human":
                human_text = _extract_message_text(msg)
                # Find the immediately following assistant message
                j = i + 1
                while j < len(messages) and (messages[j].get("sender") or "").lower() != "assistant":
                    j += 1

                if j < len(messages):
                    assistant_text = _extract_message_text(messages[j])
                    if human_text.strip() and assistant_text.strip():
                        turns.append(Turn(
                            prompt     = human_text,
                            response   = assistant_text,
                            timestamp  = msg.get("created_at") or datetime.now(timezone.utc).isoformat(),
                            session_id = session_id,
                            tags       = ["batch-import", "claude-export"],
                        ))
                    i = j + 1
                else:
                    i += 1
            else:
                i += 1

        if turns:
            yield name, turns


def _extract_message_text(msg: dict) -> str:
    """
    Pull text from a Claude message regardless of export format version.
    Handles: plain "text" field, content array with text blocks, raw string content.
    """
    # Format v1: simple text field
    if "text" in msg and isinstance(msg["text"], str):
        return msg["text"]

    # Format v2: content is an array of typed blocks
    content = msg.get("content", [])
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)

    # Format v3: content is a plain string
    if isinstance(content, str):
        return content

    return ""


# ── Plain-text parser ──────────────────────────────────────────────────────────

# Matches lines like "User:", "HUMAN:", "Assistant:", "AI:", etc.
_ROLE_RE = re.compile(
    r"(?m)^(?P<role>human|user|assistant|ai)\s*:\s*",
    re.IGNORECASE,
)


def parse_text_file(path: Path) -> Iterator[tuple[str, list[Turn]]]:
    """
    Parse a plain-text transcript where turns are delimited by role markers:
      User: …
      Assistant: …
    """
    text       = path.read_text(encoding="utf-8")
    session_id = str(uuid.uuid4())
    turns: list[Turn] = []

    # Split on role markers; result is [pre, role1, body1, role2, body2, …]
    segments = _ROLE_RE.split(text)

    i = 1   # skip leading pre-text
    while i + 1 < len(segments):
        role = segments[i].lower().strip()
        body = segments[i + 1].strip()
        i += 2

        if role in ("human", "user") and body:
            # Expect the very next segment to be an assistant turn
            if i + 1 < len(segments) and segments[i].lower().strip() in ("assistant", "ai"):
                assistant_body = segments[i + 1].strip()
                i += 2
                if body and assistant_body:
                    turns.append(Turn(
                        prompt     = body,
                        response   = assistant_body,
                        session_id = session_id,
                        tags       = ["batch-import", "text-import"],
                    ))

    if turns:
        yield path.stem, turns


# ── Claude memories parser ────────────────────────────────────────────────────

def parse_claude_memories(path: Path) -> Iterator[tuple[str, list[Turn]]]:
    """
    Parse memories.json from a Claude.ai data export.

    Format: a JSON array of objects, each with a "conversations_memory" key
    containing a markdown-formatted text blob describing what Claude remembers
    about the user.

    Each blob is ingested as a synthetic turn so the extraction worker can
    decompose it into entities, facts, and episodes in the knowledge graph.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else [raw]

    turns: list[Turn] = []
    session_id = str(uuid.uuid4())

    for i, item in enumerate(items):
        # Primary key used by Claude's export
        memory_text = (
            item.get("conversations_memory")
            or item.get("memory")
            or item.get("content")
            or (item if isinstance(item, str) else None)
        )
        if not memory_text or not memory_text.strip():
            continue

        # Wrap as a synthetic Q&A so it flows through the standard /ingest path.
        # The "question" gives Graphiti's LLM the extraction hint; the "answer"
        # is the full memory blob — the richest signal we can give the graph.
        turns.append(Turn(
            prompt     = "What are the key facts, background, and context about this person?",
            response   = memory_text.strip(),
            session_id = session_id,
            tags       = ["batch-import", "claude-memory-export"],
        ))

    if turns:
        yield "claude-memories", turns


# ── Perplexity JSON parser ────────────────────────────────────────────────────

_NO_SPACE = "__no_space__"


def _space_from_tags(tags: list[str]) -> str:
    """Extract the Perplexity Space name from a turn's tag list, or _NO_SPACE."""
    for t in tags:
        if isinstance(t, str) and t.startswith("space:"):
            return t[6:]
    return _NO_SPACE


def parse_perplexity_json(path: Path) -> Iterator[tuple[str, list[Turn]]]:
    """
    Parse the JSON file produced by scripts/perplexity_export.py.

    Yields one (space_name, [Turn, …]) group per Perplexity Space so that
    the import loop can assign each Space its own scope from
    config/scopes.yaml → perplexity_space_scopes.

    Threads with no Space assigned are grouped under the sentinel key
    "__no_space__" and fall through to the configured default_scope.

    Format expected:
      {
        "source": "perplexity",
        "turns": [
          { "prompt": "…", "response": "…", "timestamp": "…",
            "session_id": "…",
            "tags": ["batch-import", "perplexity-export", "space:My Space", …] }
        ]
      }
    """
    data  = json.loads(path.read_text(encoding="utf-8"))
    items = data.get("turns", []) if isinstance(data, dict) else data

    if not items:
        return

    # Group turns by Space (preserving insertion order for predictable output)
    groups: dict[str, list[Turn]] = defaultdict(list)

    for item in items:
        prompt   = (item.get("prompt")   or "").strip()
        response = (item.get("response") or "").strip()
        if not prompt or not response:
            continue

        tags  = item.get("tags") or ["batch-import", "perplexity-export"]
        space = _space_from_tags(tags)

        groups[space].append(Turn(
            prompt     = prompt,
            response   = response,
            timestamp  = item.get("timestamp") or datetime.now(timezone.utc).isoformat(),
            session_id = item.get("session_id") or str(uuid.uuid4()),
            tags       = tags,
        ))

    for space, turns in groups.items():
        yield space, turns


# ── SQLite requeue ─────────────────────────────────────────────────────────────

def requeue_sqlite(db_path: Path, limit: int = 1000) -> Iterator[tuple[str, list[Turn]]]:
    """
    Read events from SQLite that have extracted=0 and yield them as Turns
    so they pass through the /ingest endpoint and re-enter the extraction queue.
    """
    if not db_path.exists():
        print(f"ERROR: SQLite DB not found at {db_path}", file=sys.stderr)
        return

    conn   = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    cursor = conn.execute(
        "SELECT event_id, timestamp, prompt, response, scope, session_id, tags "
        "FROM events WHERE extracted = 0 ORDER BY timestamp ASC LIMIT ?",
        (limit,),
    )
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        print("No unextracted events found in SQLite.")
        return

    turns = [
        Turn(
            prompt     = row["prompt"],
            response   = row["response"],
            timestamp  = row["timestamp"] or datetime.now(timezone.utc).isoformat(),
            session_id = row["session_id"] or str(uuid.uuid4()),
            tags       = json.loads(row["tags"] or "[]") + ["requeued"],
        )
        for row in rows
    ]
    yield "sqlite-requeue", turns


# ── Ingest client ──────────────────────────────────────────────────────────────

def ingest_batch(
    client:      httpx.Client,
    gateway_url: str,
    source_app:  str,
    scope:       str,
    turns:       list[Turn],
    dry_run:     bool = False,
) -> int:
    """POST a batch of turns to /ingest. Returns count accepted."""
    if dry_run:
        return len(turns)

    payload = {
        "source_app": source_app,
        "scope":      scope,
        "events":     [t.to_dict() for t in turns],
    }
    resp = client.post(f"{gateway_url}/ingest", json=payload, timeout=60)
    resp.raise_for_status()
    return resp.json().get("accepted", len(turns))


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        prog            = "import_transcripts",
        description     = "Batch-import transcripts into the aimkgg memory gateway.",
        formatter_class = argparse.RawDescriptionHelpFormatter,
        epilog          = __doc__,
    )
    parser.add_argument(
        "--source", required=True,
        choices=["claude-json", "claude-memories", "perplexity-json", "text", "requeue"],
        help="Input format",
    )
    parser.add_argument(
        "--file", type=Path,
        help="Path to input file or directory (not needed for --source requeue)",
    )
    parser.add_argument(
        "--scope", default=None,
        help=(
            "Memory scope for all imported turns. "
            "For --source perplexity-json this is optional: if omitted, each "
            "Perplexity Space is mapped to its own scope via the "
            "perplexity_space_scopes table in config/scopes.yaml. "
            "Pass an explicit scope to override that mapping and bucket "
            f"everything together (e.g. --scope global:work). "
            f"For all other sources the default is '{DEFAULT_SCOPE}'."
        ),
    )
    parser.add_argument(
        "--gateway", default=DEFAULT_GATEWAY,
        help=f"Gateway base URL (default: {DEFAULT_GATEWAY})",
    )
    parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH,
        help=f"Turns per /ingest request (default: {DEFAULT_BATCH})",
    )
    parser.add_argument(
        "--db-path", type=Path,
        default=Path("data/sqlite/transcripts.db"),
        help="SQLite path for --source requeue (default: data/sqlite/transcripts.db)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Preview what would be imported without sending anything",
    )
    args = parser.parse_args()

    if args.source in ("claude-json", "claude-memories", "perplexity-json", "text") and not args.file:
        parser.error(f"--file is required for --source {args.source}")

    # ── Collect conversations ──────────────────────────────────────────────────
    conversations: list[tuple[str, list[Turn]]] = []

    if args.source == "claude-json":
        path = args.file
        if path.is_dir():
            # Standard export uses conversations.json; project exports use UUID-named files
            candidates = sorted(path.glob("**/conversations.json"))
            if not candidates:
                candidates = sorted(
                    p for p in path.glob("**/*.json")
                    if p.name not in ("memories.json", "users.json")
                )
            if not candidates:
                print(f"ERROR: No conversation JSON files found under {path}", file=sys.stderr)
                sys.exit(1)
            print(f"Found {len(candidates)} file(s) to import.")
            for p in candidates:
                try:
                    conversations.extend(parse_claude_json(p))
                except Exception as exc:
                    print(f"  WARNING: skipping {p.name} — {exc}", file=sys.stderr)
        else:
            conversations = list(parse_claude_json(path))

    elif args.source == "perplexity-json":
        conversations = list(parse_perplexity_json(args.file))
        # Build space→scope lookup (ignored when --scope is explicitly passed)
        _space_scope_map, _space_default = load_space_scope_map()

    elif args.source == "claude-memories":
        conversations = list(parse_claude_memories(args.file))

    elif args.source == "text":
        if args.file.is_dir():
            files = sorted(args.file.glob("*.txt")) + sorted(args.file.glob("*.md"))
            for f in files:
                conversations.extend(parse_text_file(f))
        else:
            conversations = list(parse_text_file(args.file))

    elif args.source == "requeue":
        conversations = list(requeue_sqlite(args.db_path))

    if not conversations:
        print("No turns found — nothing to import.")
        sys.exit(0)

    total_turns = sum(len(turns) for _, turns in conversations)

    # ── Determine scope strategy ───────────────────────────────────────────────
    # For perplexity-json without an explicit --scope: use per-Space config.
    # For everything else (or when --scope is explicitly set): single flat scope.
    use_space_scopes = (args.source == "perplexity-json" and args.scope is None)
    flat_scope       = args.scope or DEFAULT_SCOPE

    def _resolve_scope(group_name: str) -> str:
        """Return the scope for a conversation group."""
        if use_space_scopes:
            if group_name == _NO_SPACE:
                return _space_default
            return _space_scope_map.get(group_name, _space_default)
        return flat_scope

    # ── Summary header ─────────────────────────────────────────────────────────
    prefix = "[DRY RUN] " if args.dry_run else ""
    print(f"\n{prefix}Import plan")
    print("─" * 50)
    print(f"  Source        : {args.source}")
    print(f"  Conversations : {len(conversations)}")
    print(f"  Turns total   : {total_turns}")
    if use_space_scopes:
        print(f"  Scope         : per-Space (from config/scopes.yaml)")
        print(f"  Default scope : {_space_default}")
    else:
        print(f"  Scope         : {flat_scope}")
    print(f"  Gateway       : {args.gateway}")
    print(f"  Batch size    : {args.batch_size}")
    print()

    # ── Dry-run preview ────────────────────────────────────────────────────────
    if args.dry_run:
        for name, turns in conversations:
            scope_label = _resolve_scope(name)
            display_name = name if name != _NO_SPACE else "(no space)"
            print(f"  [{len(turns):4d} turns]  {display_name}  →  {scope_label}")
            for t in turns[:2]:
                print(f"             Q: {t.prompt[:90].rstrip()}")
                print(f"             A: {t.response[:90].rstrip()}")
            if len(turns) > 2:
                print(f"             … and {len(turns) - 2} more turn(s)")
        print()
        print("Dry run complete — nothing was sent.")
        return

    # ── Live import ────────────────────────────────────────────────────────────
    with httpx.Client() as client:
        # Health check
        try:
            health = client.get(f"{args.gateway}/health", timeout=10)
            health.raise_for_status()
            status = health.json()
            print(f"Gateway  : {status.get('status', 'unknown')}  "
                  f"(graph: {status.get('graph')}, db: {status.get('db')})")
        except Exception as exc:
            print(f"ERROR: Gateway not reachable at {args.gateway}", file=sys.stderr)
            print(f"       {exc}", file=sys.stderr)
            print("       Start it with: bash scripts/start_gateway.sh", file=sys.stderr)
            sys.exit(1)
        print()

        total_accepted = 0
        total_errors   = 0

        for idx, (name, turns) in enumerate(conversations, 1):
            scope        = _resolve_scope(name)
            display_name = name if name != _NO_SPACE else "(no space)"
            label        = f"[{idx}/{len(conversations)}] {display_name}"
            scope_suffix = f"  [{scope}]" if use_space_scopes else ""
            print(f"{label} ({len(turns)} turns){scope_suffix} ", end="", flush=True)
            convo_accepted = 0

            for i in range(0, len(turns), args.batch_size):
                batch = turns[i : i + args.batch_size]
                try:
                    accepted = ingest_batch(
                        client      = client,
                        gateway_url = args.gateway,
                        source_app  = f"import-{args.source}",
                        scope       = scope,
                        turns       = batch,
                    )
                    convo_accepted  += accepted
                    total_accepted  += accepted
                    print(".", end="", flush=True)
                except httpx.HTTPStatusError as exc:
                    total_errors += len(batch)
                    print(f"\n  HTTP {exc.response.status_code}: {exc.response.text[:200]}", file=sys.stderr)
                except Exception as exc:
                    total_errors += len(batch)
                    print(f"\n  ERROR: {exc}", file=sys.stderr)

            print(f"  ✓ {convo_accepted} accepted")

        # ── Final report ───────────────────────────────────────────────────────
        print()
        print("─" * 50)
        print(f"Import complete.")
        print(f"  Accepted : {total_accepted}")
        if total_errors:
            print(f"  Errors   : {total_errors}  (those turns were NOT imported)")
        print()

        wait_s = 30   # default EXTRACTION_INTERVAL_SECONDS
        est_minutes = max(1, (total_accepted * 2) // 60)
        print("The extraction worker will start processing within ~30s.")
        if total_accepted > 30:
            print(f"With {total_accepted} turns, full graph extraction will take")
            print(f"roughly {est_minutes}–{est_minutes * 2} minutes at ~2s per turn.")
            print()
            print("Watch progress:")
            print("  # events remaining in queue:")
            print("  sqlite3 data/sqlite/transcripts.db 'SELECT count(*) FROM events WHERE extracted=0'")
            print()
            print("  # tail gateway logs (if running via launchd):")
            print("  tail -f logs/gateway-launchd.log")


if __name__ == "__main__":
    main()
