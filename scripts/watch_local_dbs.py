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
  HERMES_SCOPE            default: global:work
  OPENCODE_SCOPE          default: global:work
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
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

# ── Logging ────────────────────────────────────────────────────────────────────

(_ROOT / "logs").mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(_ROOT / "logs" / "watcher.log"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("aimkgg.watcher")


# ── State management ───────────────────────────────────────────────────────────

def load_state() -> dict:
    """Load persisted last-seen IDs from disk."""
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception as exc:
            logger.warning("Could not read state file (%s), starting fresh", exc)
    return {"hermes": {"last_id": 0}, "opencode": {"last_id": 0}}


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


def extract_opencode_turns(db_path: Path, last_id: int) -> tuple[list[dict], int]:
    """
    Read new rows from Opencode opencode.db since last_id.

    Real schema (confirmed from sst/opencode source):
      message table:  id TEXT, session_id TEXT, data TEXT (JSON), time_created INTEGER
      part table:     id TEXT, session_id TEXT, message_id TEXT, data TEXT (JSON), time_created INTEGER

    role is inside data JSON: data->>'role'  (not a direct column)
    Parts use {"type": "text", "text": "..."} format inside their data JSON.

    Returns (turns, new_last_id).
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

        finally:
            conn.close()

    except sqlite3.OperationalError as exc:
        logger.warning("Opencode DB read error (%s): %s", db_path, exc)
        return [], last_id

    if not msg_rows:
        return [], last_id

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
        return [], highest_rowid

    turns, new_id = pair_messages(messages)
    new_last_id = max(highest_rowid, new_id)

    if turns:
        logger.debug("Opencode: %d new turn(s) from %d raw messages", len(turns), len(msg_rows))

    return turns, new_last_id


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

        if not rollout.exists():
            continue

        all_turns = parse_codex_rollout(rollout, sid)
        already   = updated_seen.get(sid, 0)
        fresh     = all_turns[already:]

        if fresh:
            new_turns.extend(fresh)
            updated_seen[sid] = already + len(fresh)
            logger.debug(
                "Codex: session %s — %d total turn(s), %d new",
                sid[:20], len(all_turns), len(fresh),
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
        turns, new_id = extract_opencode_turns(opencode_db, last_id)
        if turns:
            ok = await post_turns(turns, "opencode", OPENCODE_SCOPE, client, dry_run=dry_run)
            if ok:
                state.setdefault("opencode", {})["last_id"]  = new_id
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
            ok = await post_turns(turns, "codex", CODEX_SCOPE, client, dry_run=dry_run)
            if ok:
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
        "Watcher starting | poll=%ds | gateway=%s | hermes=%s | opencode=%s | codex=%s",
        POLL_INTERVAL, GATEWAY_URL,
        HERMES_DB if HERMES_DB.exists() else "(not found)",
        opencode_db or "(not found)",
        CODEX_STATE_DB if CODEX_STATE_DB.exists() else "(not found)",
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
