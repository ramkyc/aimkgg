"""
watch_local_dbs.py
──────────────────
Real-time ingestion daemon for local AI tool databases.

Polls Hermes (~/.hermes/state.db) and Opencode (~/.opencode/opencode.db)
every WATCHER_POLL_INTERVAL seconds (default: 30), extracts new conversation
turns, and POSTs them to the aimkgg gateway (/ingest) for extraction into
the memory graph.

State (last-seen row IDs) is persisted in data/watcher_state.json so the
daemon survives restarts without re-ingesting old turns.

Pairing logic:
  Within each session, consecutive user→assistant messages are paired into
  turns.  An in-flight user message with no assistant reply yet is held over
  to the next poll — last_id only advances on complete pairs.

Usage:
  python scripts/watch_local_dbs.py           # run forever
  python scripts/watch_local_dbs.py --once    # single pass, then exit
  python scripts/watch_local_dbs.py --dry-run # print turns, don't POST
  python scripts/watch_local_dbs.py --reset   # clear state, re-ingest all

Environment variables:
  GATEWAY_URL             default: http://localhost:9000
  WATCHER_POLL_INTERVAL   seconds between polls, default: 30
  HERMES_HOME             default: ~/.hermes
  HERMES_SCOPE            default: global:work (used if session table has no path)
  OPENCODE_SCOPE          default: global:work (used if session table has no path)
  CODEX_SCOPE             default: global:work (used if threads table has no cwd)

Scope inference:
  For Opencode, the watcher queries the session table for a workspace path column
  (tries: path, cwd, workspace, directory, working_dir).  If found, each session's
  scope is inferred from its path using the ~/Developer/<project>/ convention,
  so turns from different projects land in their correct namespaces automatically.
  Falls back to OPENCODE_SCOPE when the column is absent (older Opencode builds).

  For Codex, the watcher reads the cwd column from the threads table (added in
  Codex ≥ 0.130).  Falls back to CODEX_SCOPE for older builds.

  Hermes currently uses a fixed HERMES_SCOPE (sessions table schema varies by build).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

# ── Paths & config ─────────────────────────────────────────────────────────────

_ROOT = Path(__file__).parents[1]

GATEWAY_URL       = os.environ.get("GATEWAY_URL", "http://localhost:9000")
POLL_INTERVAL     = int(os.environ.get("WATCHER_POLL_INTERVAL", "30"))
POST_TIMEOUT      = 30.0
STATE_FILE        = _ROOT / "data" / "watcher_state.json"

HERMES_HOME       = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
HERMES_DB         = HERMES_HOME / "state.db"
HERMES_SCOPE      = os.environ.get("HERMES_SCOPE", "global:work")

OPENCODE_DB_CANDIDATES: list[Path] = [
    Path.home() / ".opencode" / "opencode.db",
    Path.home() / ".local" / "share" / "opencode" / "opencode.db",
    Path.home() / "Library" / "Application Support" / "opencode" / "opencode.db",
]
OPENCODE_SCOPE = os.environ.get("OPENCODE_SCOPE", "global:work")

CODEX_HOME      = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
CODEX_STATE_DB  = CODEX_HOME / "state_5.sqlite"
CODEX_SCOPE     = os.environ.get("CODEX_SCOPE", "global:work")

ANTIGRAW_DIRS = [
    Path.home() / ".gemini" / "antigravity" / "brain",
    Path.home() / ".gemini" / "antigravity-backup" / "brain",
    Path.home() / ".gemini" / "antigravity-ide" / "brain",
]
ANTIGRAW_SCOPE = os.environ.get("ANTIGRAW_SCOPE", "global:work")
ANTIGRAW_HISTORICAL_FILE = _ROOT / "data" / "antigravity_imported.json"


# ── CWD-based scope inference ──────────────────────────────────────────────────

def _scope_from_path(path_str: str | None, default: str = "global:work") -> str:
    """
    Infer memory scope from a filesystem path.

    Looks for a ~/Developer/<project>/ segment and returns project:<project>.
    Falls back to *default* when the pattern is not found (e.g. the path does
    not pass through a Developer directory).

    Examples:
      /Users/alice/Developer/myapp/src  → project:myapp
      /home/alice/Developer/aimkgg      → project:aimkgg
      /tmp/scratch                      → default
    """
    if not path_str:
        return default
    try:
        parts = Path(path_str).parts
        for i, part in enumerate(parts):
            if part == "Developer" and i + 1 < len(parts):
                project = parts[i + 1]
                if project and not project.startswith("."):
                    return f"project:{project}"
    except Exception:
        pass
    return default


def _query_opencode_scope_map(
    conn: sqlite3.Connection,
    session_ids: list[str],
) -> dict[str, str]:
    """
    Try to build a {session_id: scope} map from the Opencode session table.

    Attempts several table/column name combinations that have appeared across
    Opencode versions.  Returns an empty dict if the table or column is absent
    (caller falls back to OPENCODE_SCOPE env var).
    """
    if not session_ids:
        return {}
    placeholders = ",".join("?" * len(session_ids))
    for table in ("session", "sessions"):
        for col in ("path", "cwd", "workspace", "directory", "working_dir"):
            try:
                rows = conn.execute(
                    f"SELECT id, {col} FROM {table} WHERE id IN ({placeholders})",
                    session_ids,
                ).fetchall()
                return {
                    str(r[0]): _scope_from_path(str(r[1]) if r[1] else None, OPENCODE_SCOPE)
                    for r in rows
                }
            except sqlite3.OperationalError:
                continue
    return {}

# ── Logging ────────────────────────────────────────────────────────────────────

(_ROOT / "logs").mkdir(parents=True, exist_ok=True)

# Single handler: stdout only.
# When run under launchd the plist redirects stdout → logs/watcher.log, so
# no FileHandler is needed here — adding one would cause every line to appear
# twice (once from this handler, once captured from stdout by launchd).
# When run manually from a terminal, output goes straight to the screen.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("aimkgg.watcher")


# ── State management ───────────────────────────────────────────────────────────

def load_state() -> dict:
    """Load persisted last-seen IDs from disk."""
    state = {"hermes": {"last_id": 0}, "opencode": {"last_id": 0}, "codex": {"last_ts": 0}, "antigravity": {"sessions": {}}}
    if STATE_FILE.exists():
        try:
            loaded = json.loads(STATE_FILE.read_text())
            # Safely merge to support older state file formats
            for k, v in loaded.items():
                if isinstance(v, dict):
                    state.setdefault(k, {}).update(v)
                else:
                    state[k] = v
        except Exception as exc:
            logger.warning("Could not read state file (%s), starting fresh", exc)
    return state


def save_state(state: dict) -> None:
    """Persist last-seen IDs to disk."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ── Core pairing algorithm (pure — no I/O, easy to unit-test) ─────────────────

def pair_messages(messages: list[dict]) -> tuple[list[dict], int]:
    """
    Pair consecutive user→assistant messages within each session into turns.

    Algorithm:
      For each session, track a pending_user slot.  When we see a 'user'
      message we store it.  When we see an 'assistant' message and
      pending_user is set, we emit a turn and advance the high-water mark
      to the assistant message's id.

    Returns:
      (turns, highest_assistant_id_consumed)

    The caller uses highest_assistant_id_consumed as the new last_id.
    Any unpaired user message at the tail stays below last_id and will be
    re-fetched on the next poll once its assistant reply arrives.
    """
    by_session: dict[str, list[dict]] = {}
    for m in messages:
        by_session.setdefault(str(m["session_id"]), []).append(m)

    turns: list[dict] = []
    highest_id: int = 0

    for sid, msgs in by_session.items():
        pending_user: dict | None = None
        for msg in msgs:
            role = msg.get("role", "")
            if role == "user":
                pending_user = msg
            elif role == "assistant" and pending_user is not None:
                turns.append({
                    "prompt":     pending_user["content"],
                    "response":   msg["content"],
                    "session_id": sid,
                    "timestamp":  pending_user.get("timestamp") or msg.get("timestamp"),
                    "agent_id":   msg.get("agent_id", ""),
                })
                highest_id = max(highest_id, int(msg["id"]))
                pending_user = None
            # assistant with no pending user → skip (can happen after reset)

    return turns, highest_id


# ── Hermes extraction ──────────────────────────────────────────────────────────

def extract_hermes_turns(db_path: Path, last_id: int) -> tuple[list[dict], int]:
    """
    Read new rows from Hermes state.db since last_id.

    Schema (hermes messages table):
      id INTEGER PK, session_id TEXT, role TEXT, content TEXT, timestamp TEXT

    Returns (turns, new_last_id).  new_last_id == last_id when nothing new.
    """
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT id, session_id, role, content, timestamp "
                "FROM messages "
                "WHERE id > ? "
                "  AND role IN ('user', 'assistant') "
                "  AND content IS NOT NULL "
                "  AND TRIM(content) != '' "
                "ORDER BY session_id, id ASC",
                (last_id,),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        logger.warning("Hermes DB read error (%s): %s", db_path, exc)
        return [], last_id

    if not rows:
        return [], last_id

    messages = [dict(r) for r in rows]
    turns, new_id = pair_messages(messages)
    new_last_id = max(last_id, new_id)

    if turns:
        logger.debug("Hermes: %d new turn(s) from %d raw messages", len(turns), len(rows))

    return turns, new_last_id


# ── Opencode extraction ────────────────────────────────────────────────────────

def find_opencode_db() -> Path | None:
    """Return the first Opencode DB path that exists, or None."""
    for candidate in OPENCODE_DB_CANDIDATES:
        if candidate.exists():
            return candidate
    return None


def _opencode_text(data_json: str | None, message_id: str, parts_by_msg: dict) -> str:
    """
    Extract plain text from an Opencode message row using three fallback strategies:
      1. Inline 'parts' array in the data JSON blob (type='text' only)
      2. Separate 'part' table rows (already parsed as dicts, keyed by message_id)
      3. Direct 'content' field in the data JSON blob
    Skips tool-call, tool-result, step-start, reasoning, and other non-text part types.
    Opencode parts use {"type": "text", "text": "..."} format (not "content").
    """
    data: dict = {}
    if data_json:
        try:
            data = json.loads(data_json)
        except json.JSONDecodeError:
            pass

    # Strategy 1: inline parts in message data JSON
    for part in data.get("parts", []):
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text", "")
            if text:
                return text.strip()

    # Strategy 2: separate part table (parts already parsed as dicts)
    for part in parts_by_msg.get(str(message_id), []):
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text", "")
            if text:
                return text.strip()

    # Strategy 3: direct content field (older schema fallback)
    content = data.get("content")
    if content:
        return str(content).strip()

    return ""


def extract_opencode_turns(
    db_path: Path, last_id: int
) -> tuple[list[dict], int, dict[str, str]]:
    """
    Read new rows from Opencode opencode.db since last_id.

    Real schema (confirmed from sst/opencode source):
      message table:  id TEXT, session_id TEXT, data TEXT (JSON), time_created INTEGER
      part table:     id TEXT, session_id TEXT, message_id TEXT, data TEXT (JSON), time_created INTEGER

    role is inside data JSON: data->>'role'  (not a direct column)
    Parts use {"type": "text", "text": "..."} format inside their data JSON.

    Returns (turns, new_last_id, scope_map) where scope_map is a
    {session_id: scope} dict built by querying the session table for the
    workspace path.  If the session table or path column is absent the dict
    is empty and callers fall back to OPENCODE_SCOPE.
    """
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            # Fetch all new rows — role is in JSON so we can't filter in SQL
            try:
                msg_rows = conn.execute(
                    "SELECT rowid, id, session_id, data, time_created "
                    "FROM message "
                    "WHERE rowid > ? "
                    "ORDER BY session_id, time_created ASC",
                    (last_id,),
                ).fetchall()
            except sqlite3.OperationalError:
                # Fallback: some builds expose role directly or use different col name
                msg_rows = conn.execute(
                    "SELECT rowid, id, session_id, data, rowid AS time_created "
                    "FROM message WHERE rowid > ? ORDER BY session_id, rowid ASC",
                    (last_id,),
                ).fetchall()

            # Load parts for these messages (best-effort); part.data is a JSON blob
            parts_by_msg: dict[str, list[dict]] = {}
            if msg_rows:
                msg_ids = [r["id"] for r in msg_rows]
                placeholders = ",".join("?" * len(msg_ids))
                try:
                    part_rows = conn.execute(
                        f"SELECT message_id, data FROM part "
                        f"WHERE message_id IN ({placeholders})",
                        msg_ids,
                    ).fetchall()
                    for pr in part_rows:
                        try:
                            pdata = json.loads(pr["data"])
                        except (json.JSONDecodeError, TypeError):
                            continue
                        parts_by_msg.setdefault(pr["message_id"], []).append(pdata)
                except sqlite3.OperationalError:
                    pass  # part table may not exist in all versions

            # Build scope map while connection is still open
            session_ids = list({r["session_id"] for r in (msg_rows or []) if r["session_id"]})
            scope_map = _query_opencode_scope_map(conn, session_ids)

        finally:
            conn.close()

    except sqlite3.OperationalError as exc:
        logger.warning("Opencode DB read error (%s): %s", db_path, exc)
        return [], last_id, {}

    if not msg_rows:
        return [], last_id, {}

    messages: list[dict] = []
    highest_rowid = last_id
    for row in msg_rows:
        highest_rowid = max(highest_rowid, row["rowid"])
        # Extract role from data JSON
        try:
            mdata = json.loads(row["data"])
        except (json.JSONDecodeError, TypeError):
            continue
        role = mdata.get("role", "")
        if role not in ("user", "assistant"):
            continue
        text = _opencode_text(row["data"], row["id"], parts_by_msg)
        if not text:
            continue
        messages.append({
            "id":         row["rowid"],
            "session_id": row["session_id"],
            "role":       role,
            "content":    text,
            "timestamp":  str(row["time_created"]) if row["time_created"] else None,
        })

    if not messages:
        # Saw rows but none were user/assistant text — still advance rowid
        # so we don't re-scan them every poll
        return [], highest_rowid, scope_map

    turns, new_id = pair_messages(messages)
    new_last_id = max(highest_rowid, new_id)

    if turns:
        logger.debug("Opencode: %d new turn(s) from %d raw messages", len(turns), len(msg_rows))
        if scope_map:
            logger.debug("Opencode: resolved %d session scope(s) from DB", len(scope_map))

    return turns, new_last_id, scope_map


# ── Codex extraction ──────────────────────────────────────────────────────────

def parse_codex_rollout(rollout_path: Path, session_id: str) -> list[dict]:
    """
    Parse a Codex JSONL rollout file and extract user→assistant turn pairs.

    Codex JSONL format (relevant event types):
      - User turns:      type="event_msg", payload.type="user_message", payload.message
      - Assistant turns: type="event_msg", payload.type="agent_message", payload.phase="final"

    Only "final" phase agent messages are used (not "commentary" status updates).
    Returns a list of {prompt, response, session_id, timestamp} dicts.
    """
    turns: list[dict] = []
    pending_user: dict | None = None

    try:
        text = rollout_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        logger.warning("Codex: could not read rollout %s: %s", rollout_path, exc)
        return []

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        if event.get("type") != "event_msg":
            continue

        payload = event.get("payload", {})
        ptype   = payload.get("type", "")
        ts      = event.get("timestamp", "")

        if ptype == "user_message":
            msg = payload.get("message", "").strip()
            if msg:
                pending_user = {"text": msg, "timestamp": ts}

        elif ptype == "agent_message" and payload.get("phase") != "commentary":
            # Accept: phase="final_answer" (current Codex), phase=None (older Codex < 0.130)
            # Reject: phase="commentary" (in-progress status updates)
            msg = payload.get("message", "").strip()
            if msg and pending_user:
                turns.append({
                    "prompt":     pending_user["text"],
                    "response":   msg,
                    "session_id": session_id,
                    "timestamp":  pending_user["timestamp"],
                })
                pending_user = None

    return turns


def extract_codex_turns(
    state_db: Path,
    last_ts: int,
    sessions_seen: dict[str, int],
) -> tuple[list[dict], int, dict[str, int]]:
    """
    Read new/updated Codex threads from state_5.sqlite since last_ts.

    Tracks per-session turn counts so re-opened sessions yield only the
    newly appended turns, not the whole history again.

    Returns (new_turns, new_last_ts, updated_sessions_seen).
    """
    try:
        conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            # Try to include cwd column if it exists (Codex >= 0.130-ish)
            try:
                rows = conn.execute(
                    "SELECT id, rollout_path, updated_at, cwd FROM threads "
                    "WHERE updated_at > ? AND archived = 0 "
                    "ORDER BY updated_at ASC",
                    (last_ts,),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute(
                    "SELECT id, rollout_path, updated_at FROM threads "
                    "WHERE updated_at > ? AND archived = 0 "
                    "ORDER BY updated_at ASC",
                    (last_ts,),
                ).fetchall()
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        logger.warning("Codex DB read error (%s): %s", state_db, exc)
        return [], last_ts, sessions_seen

    if not rows:
        return [], last_ts, sessions_seen

    new_turns: list[dict]   = []
    new_ts                  = last_ts
    updated_seen            = dict(sessions_seen)

    for row in rows:
        new_ts  = max(new_ts, int(row["updated_at"]))
        sid     = row["id"]
        rollout = Path(row["rollout_path"])
        # cwd column present in newer Codex builds; absent in older ones
        cwd     = row["cwd"] if "cwd" in row.keys() else None

        if not rollout.exists():
            continue

        all_turns = parse_codex_rollout(rollout, sid)
        already   = updated_seen.get(sid, 0)
        fresh     = all_turns[already:]

        if fresh:
            # Attach cwd to each turn so run_once can resolve the scope
            if cwd:
                for t in fresh:
                    t["cwd"] = cwd
            new_turns.extend(fresh)
            updated_seen[sid] = already + len(fresh)
            logger.debug(
                "Codex: session %s — %d total turn(s), %d new  cwd=%s",
                sid[:20], len(all_turns), len(fresh), cwd or "(unknown)",
            )

    return new_turns, new_ts, updated_seen


# ── Gateway POST ───────────────────────────────────────────────────────────────

async def post_turns(
    turns: list[dict],
    source_app: str,
    scope: str,
    client: httpx.AsyncClient,
    dry_run: bool = False,
) -> bool:
    """
    POST a list of turns to the gateway /ingest endpoint.
    Returns True on success, False on any failure (caller should not advance state).
    """
    if not turns:
        return True

    if dry_run:
        for t in turns:
            logger.info(
                "[dry-run] %s | scope=%s | prompt=%.70s…",
                source_app, scope, t["prompt"].replace("\n", " "),
            )
        return True

    def _build_event(t: dict) -> dict:
        # RawTurn.session_id and .timestamp are typed `str` (not `str | None`).
        # Sending JSON null triggers a 422; omit the field to use default_factory.
        # Hermes stores timestamps as float Unix epoch — convert to ISO string.
        event: dict = {
            "prompt":   t["prompt"],
            "response": t["response"],
            "agent_id": source_app,
            "tags":     ["watcher", source_app],
        }
        if t.get("session_id"):
            event["session_id"] = t["session_id"]
        ts = t.get("timestamp")
        if ts:
            if isinstance(ts, (int, float)):
                ts = datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
            event["timestamp"] = str(ts)
        return event

    payload = {
        "source_app": source_app,
        "scope":      scope,
        "events":     [_build_event(t) for t in turns],
    }

    try:
        resp = await client.post(
            f"{GATEWAY_URL}/ingest",
            json=payload,
            timeout=POST_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        logger.info(
            "Ingested %d %s turn(s)  [gateway accepted=%s]",
            len(turns), source_app, data.get("accepted"),
        )
        return True
    except httpx.ConnectError:
        logger.warning("Gateway unreachable at %s — will retry next poll", GATEWAY_URL)
    except httpx.HTTPStatusError as exc:
        body = ""
        try:
            body = exc.response.text
        except Exception:
            pass
        logger.error(
            "Gateway error %s for %s: %s | response body: %s | payload: %s",
            exc.response.status_code, source_app, exc,
            body[:1000],
            json.dumps(payload, indent=2)[:1000],
        )
    except Exception as exc:
        logger.error("POST failed for %s: %s", source_app, exc)
    return False


def clean_antigravity_prompt(text: str) -> str:
    """Clean prompt of XML <USER_REQUEST> wrappers and meta blocks."""
    if not text:
        return ""
    match = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return text.strip()


def parse_antigravity_turns(path: Path) -> list[dict]:
    """
    Parse an Antigravity transcript.jsonl file into complete turns.
    Each turn is {"prompt": str, "response": str, "timestamp": str}.
    Only returns fully completed turns (i.e. those with a response).
    """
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

                if t == "USER_INPUT" or (src == "USER_EXPLICIT" and t == "USER_INPUT"):
                    save_current_turn()
                    content = obj.get("content", "")
                    cleaned = clean_antigravity_prompt(content)
                    if cleaned:
                        current_prompt = cleaned
                        current_timestamp = obj.get("created_at") or obj.get("timestamp")

                elif t == "PLANNER_RESPONSE" and src == "MODEL":
                    content = obj.get("content", "")
                    if content and content.strip():
                        current_response_parts.append(content.strip())

        save_current_turn()
    except Exception as exc:
        logger.warning("Could not parse Antigravity transcript at %s: %s", path, exc)

    return turns


def find_antigravity_transcripts(dirs: list[Path]) -> list[tuple[str, Path]]:
    """
    Find all transcript.jsonl files under directories.
    De-duplicates by conversation ID (directory name 3 levels up),
    prioritizing directories in list order.
    Returns list of (conversation_id, path), sorted chronologically by mtime.
    """
    seen_ids = set()
    collected = []

    for d in dirs:
        expanded = d.expanduser()
        if not expanded.exists():
            continue
        for p in expanded.glob("**/transcript.jsonl"):
            convo_id = p.parents[2].name
            if convo_id in seen_ids:
                continue
            seen_ids.add(convo_id)
            collected.append((convo_id, p))

    collected.sort(key=lambda item: item[1].stat().st_mtime)
    return collected


def load_historical_imported_set() -> set[str]:
    """Load session IDs from data/antigravity_imported.json if it exists."""
    if ANTIGRAW_HISTORICAL_FILE.exists():
        try:
            return set(json.loads(ANTIGRAW_HISTORICAL_FILE.read_text()))
        except Exception:
            pass
    return set()


def infer_antigravity_scope(path: Path) -> str:
    """
    Infer the memory scope for an Antigravity transcript by scanning
    its log file for any Developer workspace paths.
    """
    pattern = re.compile(r"/Users/[^/]+/Developer/([a-zA-Z0-9_\-]+)")
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = pattern.search(line)
                if m:
                    return f"project:{m.group(1)}"
    except Exception as exc:
        logger.warning("Error inferring scope for Antigravity session at %s: %s", path, exc)
    return ANTIGRAW_SCOPE


# ── Single poll pass ───────────────────────────────────────────────────────────

async def run_once(
    client: httpx.AsyncClient,
    state: dict,
    dry_run: bool = False,
) -> dict:
    """
    Run one poll cycle: check each DB, extract new turns, POST to gateway.
    Mutates and returns the updated state dict.
    State is only advanced when the gateway POST succeeds.
    """
    now = datetime.now(timezone.utc).isoformat()

    # ── Hermes ────────────────────────────────────────────────────────────────
    if HERMES_DB.exists():
        last_id = state.get("hermes", {}).get("last_id", 0)
        turns, new_id = extract_hermes_turns(HERMES_DB, last_id)
        if turns:
            ok = await post_turns(turns, "hermes", HERMES_SCOPE, client, dry_run=dry_run)
            if ok:
                state.setdefault("hermes", {})["last_id"]  = new_id
                state["hermes"]["last_run"] = now
        elif new_id > last_id:
            # Saw messages but no complete pairs yet (e.g. in-flight user msg)
            # Don't advance — wait for the assistant reply
            pass
    else:
        logger.debug("Hermes DB not found at %s", HERMES_DB)

    # ── Opencode ──────────────────────────────────────────────────────────────
    opencode_db = find_opencode_db()
    if opencode_db:
        last_id = state.get("opencode", {}).get("last_id", 0)
        turns, new_id, scope_map = extract_opencode_turns(opencode_db, last_id)
        if turns:
            # Group by inferred scope so each project's turns land in the right namespace
            by_scope: dict[str, list[dict]] = {}
            for t in turns:
                sid   = str(t.get("session_id", ""))
                scope = scope_map.get(sid, OPENCODE_SCOPE)
                by_scope.setdefault(scope, []).append(t)

            all_ok = True
            for scope, scope_turns in by_scope.items():
                ok = await post_turns(scope_turns, "opencode", scope, client, dry_run=dry_run)
                if not ok:
                    all_ok = False

            if all_ok:
                state.setdefault("opencode", {})["last_id"] = new_id
                state["opencode"]["last_run"] = now
    else:
        logger.debug("Opencode DB not found in candidate paths")

    # ── Codex ─────────────────────────────────────────────────────────────────
    if CODEX_STATE_DB.exists():
        codex_state  = state.get("codex", {})
        last_ts      = codex_state.get("last_ts", 0)
        sessions     = codex_state.get("sessions", {})
        turns, new_ts, new_sessions = extract_codex_turns(CODEX_STATE_DB, last_ts, sessions)
        if turns:
            # Group by inferred scope (from cwd field attached during extraction)
            by_scope_c: dict[str, list[dict]] = {}
            for t in turns:
                cwd   = t.pop("cwd", None)   # remove before POST — not a gateway field
                scope = _scope_from_path(cwd, CODEX_SCOPE)
                by_scope_c.setdefault(scope, []).append(t)

            all_ok = True
            for scope, scope_turns in by_scope_c.items():
                ok = await post_turns(scope_turns, "codex", scope, client, dry_run=dry_run)
                if not ok:
                    all_ok = False

            if all_ok:
                state["codex"] = {
                    "last_ts":  new_ts,
                    "sessions": new_sessions,
                    "last_run": now,
                }
        elif new_ts > last_ts:
            # Threads updated but no new complete turns yet — still advance timestamp
            state["codex"] = {
                "last_ts":  new_ts,
                "sessions": new_sessions,
            }
    else:
        logger.debug("Codex state DB not found at %s", CODEX_STATE_DB)

    # ── Antigravity ───────────────────────────────────────────────────────────
    ag_files = find_antigravity_transcripts(ANTIGRAW_DIRS)
    if ag_files:
        historical_imported = load_historical_imported_set()
        ag_state = state.setdefault("antigravity", {})
        ag_sessions = ag_state.setdefault("sessions", {})
        
        # Ensure historical imports are in state so we don't re-import their existing turns
        for convo_id, path in ag_files:
            if convo_id in historical_imported and convo_id not in ag_sessions:
                turns = parse_antigravity_turns(path)
                ag_sessions[convo_id] = len(turns)
        
        for convo_id, path in ag_files:
            turns = parse_antigravity_turns(path)
            prev_turns_count = ag_sessions.get(convo_id, 0)
            
            if len(turns) > prev_turns_count:
                new_turns = turns[prev_turns_count:]
                post_payload = []
                for turn in new_turns:
                    post_payload.append({
                        "prompt": turn["prompt"],
                        "response": turn["response"],
                        "timestamp": turn["timestamp"],
                        "session_id": convo_id,
                    })
                
                scope = infer_antigravity_scope(path)
                logger.info(
                    "Antigravity: session %s — %d total turn(s), %d new | inferred scope=%s",
                    convo_id[:20], len(turns), len(new_turns), scope,
                )
                ok = await post_turns(post_payload, "antigravity", scope, client, dry_run=dry_run)
                if ok:
                    ag_sessions[convo_id] = len(turns)
                    ag_state["last_run"] = now

    return state


# ── Entry point ────────────────────────────────────────────────────────────────

async def main(args: argparse.Namespace) -> None:
    if args.reset:
        if STATE_FILE.exists():
            STATE_FILE.unlink()
        logger.info("State cleared — will re-ingest from the beginning")

    state = load_state()

    opencode_db = find_opencode_db()
    logger.info(
        "Watcher starting | poll=%ds | gateway=%s | hermes=%s | opencode=%s | codex=%s | antigravity=%d_dirs",
        POLL_INTERVAL, GATEWAY_URL,
        HERMES_DB if HERMES_DB.exists() else "(not found)",
        opencode_db or "(not found)",
        CODEX_STATE_DB if CODEX_STATE_DB.exists() else "(not found)",
        sum(1 for d in ANTIGRAW_DIRS if d.expanduser().exists()),
    )

    async with httpx.AsyncClient() as client:
        if args.once:
            state = await run_once(client, state, dry_run=args.dry_run)
            save_state(state)
            logger.info("Single pass complete. State: %s", json.dumps(state))
            return

        while True:
            try:
                state = await run_once(client, state, dry_run=args.dry_run)
                save_state(state)
            except Exception as exc:
                logger.error("Unhandled error in poll loop: %s", exc, exc_info=True)
            await asyncio.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Real-time DB watcher — ingests Hermes & Opencode turns into aimkgg"
    )
    parser.add_argument("--once",    action="store_true", help="Run one poll pass and exit")
    parser.add_argument("--reset",   action="store_true", help="Clear state and re-ingest everything")
    parser.add_argument("--dry-run", action="store_true", help="Print turns without POSTing to gateway")
    asyncio.run(main(parser.parse_args()))
