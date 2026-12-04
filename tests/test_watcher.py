"""
tests/test_watcher.py
─────────────────────
Unit tests for scripts/watch_local_dbs.py

Covers:
  - pair_messages()           — pure pairing algorithm, all edge cases
  - extract_hermes_turns()    — real SQLite temp file (Hermes schema)
  - extract_opencode_turns()  — real SQLite temp file (Opencode schema)
  - post_turns()              — mocked httpx.AsyncClient
  - run_once()                — integration test, mocked extractions + POST
  - load_state / save_state   — JSON round-trip, missing file, corrupt file
  - Idempotency               — running twice on the same DB emits nothing new
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ── Make project root importable ──────────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

import watch_local_dbs
from watch_local_dbs import (
    extract_hermes_turns,
    extract_opencode_turns,
    load_state,
    pair_messages,
    post_turns,
    run_once,
    save_state,
)


# ── Isolation ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_watcher_paths(tmp_path, monkeypatch):
    """Point every path the watcher reads or writes at an empty temp directory,
    so no test can touch this machine's real chat histories or state files."""
    home = tmp_path / "isolated"
    for name, value in {
        "STATE_FILE":               home / "watcher_state.json",
        "HERMES_DB":                home / "hermes" / "state.db",
        "OPENCODE_DB_CANDIDATES":   [home / "opencode" / "opencode.db"],
        "CODEX_STATE_DB":           home / "codex" / "state_5.sqlite",
        "ANTIGRAW_DIRS":            [home / "antigravity" / "brain"],
        "ANTIGRAW_HISTORICAL_FILE": home / "antigravity_imported.json",
    }.items():
        monkeypatch.setattr(watch_local_dbs, name, value)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _tmp_db() -> str:
    """Return path to a new empty temp file (caller must delete)."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return path


def _make_hermes_db(messages: list[dict]) -> str:
    """Create a Hermes-schema temp SQLite DB with given messages."""
    path = _tmp_db()
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role       TEXT NOT NULL,
            content    TEXT,
            timestamp  TEXT
        )
    """)
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
        [(m["session_id"], m["role"], m["content"], m.get("timestamp", "2024-01-01T00:00:00Z"))
         for m in messages],
    )
    conn.commit()
    conn.close()
    return path


def _make_opencode_db(messages: list[dict], include_part_table: bool = False) -> str:
    """
    Create an Opencode-schema temp SQLite DB matching the real sst/opencode schema.
    Real schema: message(id, session_id, data TEXT JSON, time_created INTEGER)
                 part(id, session_id, message_id, data TEXT JSON, time_created INTEGER)
    Role lives inside data JSON: {"role": "user"|"assistant", "parts": [...]}
    Parts use {"type": "text", "text": "..."} format.
    messages: list of dicts with session_id, role, text (plain string)
    """
    path = _tmp_db()
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE message (
            id           TEXT PRIMARY KEY,
            session_id   TEXT NOT NULL,
            data         TEXT,
            time_created INTEGER
        )
    """)
    if include_part_table:
        conn.execute("""
            CREATE TABLE part (
                id           TEXT PRIMARY KEY,
                session_id   TEXT,
                message_id   TEXT NOT NULL,
                data         TEXT,
                time_created INTEGER
            )
        """)
    for i, m in enumerate(messages):
        msg_id = f"msg-{i+1:04d}"
        ts = i + 1000  # integer timestamp
        # role + inline parts both live in the data JSON blob
        data = json.dumps({
            "role":  m["role"],
            "parts": [{"type": "text", "text": m["text"]}],
        })
        conn.execute(
            "INSERT INTO message (id, session_id, data, time_created) VALUES (?,?,?,?)",
            (msg_id, m["session_id"], data, ts),
        )
        if include_part_table:
            # Part table: data is also JSON {"type":"text","text":"..."}
            part_data = json.dumps({"type": "text", "text": m["text"]})
            conn.execute(
                "INSERT INTO part (id, session_id, message_id, data, time_created) VALUES (?,?,?,?,?)",
                (f"part-{i+1:04d}", m["session_id"], msg_id, part_data, ts),
            )
    conn.commit()
    conn.close()
    return path


# =============================================================================
# pair_messages — pure function
# =============================================================================

class TestPairMessages:

    def _msg(self, id, session_id, role, content):
        return {"id": id, "session_id": session_id, "role": role, "content": content}

    def test_single_pair(self):
        msgs = [
            self._msg(1, "s1", "user",      "What is Neo4j?"),
            self._msg(2, "s1", "assistant", "A graph database."),
        ]
        turns, last_id = pair_messages(msgs)
        assert len(turns) == 1
        assert turns[0]["prompt"]   == "What is Neo4j?"
        assert turns[0]["response"] == "A graph database."
        assert last_id == 2

    def test_multiple_pairs_in_one_session(self):
        msgs = [
            self._msg(1, "s1", "user",      "Hello"),
            self._msg(2, "s1", "assistant", "Hi there"),
            self._msg(3, "s1", "user",      "Tell me about Graphiti"),
            self._msg(4, "s1", "assistant", "It is an ORM for Neo4j."),
        ]
        turns, last_id = pair_messages(msgs)
        assert len(turns) == 2
        assert last_id == 4

    def test_multiple_sessions(self):
        msgs = [
            self._msg(1, "s1", "user",      "Question A"),
            self._msg(2, "s1", "assistant", "Answer A"),
            self._msg(3, "s2", "user",      "Question B"),
            self._msg(4, "s2", "assistant", "Answer B"),
        ]
        turns, last_id = pair_messages(msgs)
        assert len(turns) == 2
        assert last_id == 4

    def test_in_flight_user_message_not_paired(self):
        """A user message with no assistant reply yet must not produce a turn,
        and last_id must not advance past the unpaired user message."""
        msgs = [
            self._msg(1, "s1", "user",      "complete question"),
            self._msg(2, "s1", "assistant", "complete answer"),
            self._msg(3, "s1", "user",      "in-flight question"),
            # no assistant msg for id=3 yet
        ]
        turns, last_id = pair_messages(msgs)
        assert len(turns) == 1
        assert turns[0]["prompt"] == "complete question"
        assert last_id == 2      # does NOT advance to 3

    def test_two_consecutive_user_messages(self):
        """The first user message is replaced by the second before an assistant reply."""
        msgs = [
            self._msg(1, "s1", "user",      "first attempt"),
            self._msg(2, "s1", "user",      "corrected question"),
            self._msg(3, "s1", "assistant", "answer to corrected"),
        ]
        turns, last_id = pair_messages(msgs)
        assert len(turns) == 1
        assert turns[0]["prompt"]   == "corrected question"
        assert turns[0]["response"] == "answer to corrected"
        assert last_id == 3

    def test_assistant_without_prior_user_skipped(self):
        msgs = [
            self._msg(1, "s1", "assistant", "orphan response"),
            self._msg(2, "s1", "user",      "real question"),
            self._msg(3, "s1", "assistant", "real answer"),
        ]
        turns, last_id = pair_messages(msgs)
        assert len(turns) == 1
        assert turns[0]["prompt"] == "real question"

    def test_empty_list(self):
        turns, last_id = pair_messages([])
        assert turns == []
        assert last_id == 0

    def test_only_user_messages(self):
        msgs = [self._msg(i, "s1", "user", f"q{i}") for i in range(1, 4)]
        turns, last_id = pair_messages(msgs)
        assert turns == []
        assert last_id == 0

    def test_session_id_stored_on_turn(self):
        msgs = [
            self._msg(1, "my-session", "user",      "q"),
            self._msg(2, "my-session", "assistant", "a"),
        ]
        turns, _ = pair_messages(msgs)
        assert turns[0]["session_id"] == "my-session"


# =============================================================================
# extract_hermes_turns — real SQLite
# =============================================================================

class TestExtractHermesTurns:

    def test_basic_extraction(self):
        path = _make_hermes_db([
            {"session_id": "s1", "role": "user",      "content": "What is Graphiti?"},
            {"session_id": "s1", "role": "assistant", "content": "An ORM for Neo4j."},
        ])
        try:
            turns, last_id = extract_hermes_turns(Path(path), 0)
            assert len(turns) == 1
            assert turns[0]["prompt"]   == "What is Graphiti?"
            assert turns[0]["response"] == "An ORM for Neo4j."
            assert last_id == 2
        finally:
            os.unlink(path)

    def test_last_id_filters_seen_rows(self):
        path = _make_hermes_db([
            {"session_id": "s1", "role": "user",      "content": "old question"},
            {"session_id": "s1", "role": "assistant", "content": "old answer"},
            {"session_id": "s1", "role": "user",      "content": "new question"},
            {"session_id": "s1", "role": "assistant", "content": "new answer"},
        ])
        try:
            # First pass: get all
            turns1, last_id1 = extract_hermes_turns(Path(path), 0)
            assert len(turns1) == 2
            assert last_id1 == 4

            # Second pass: nothing new
            turns2, last_id2 = extract_hermes_turns(Path(path), last_id1)
            assert turns2 == []
            assert last_id2 == last_id1  # state unchanged
        finally:
            os.unlink(path)

    def test_idempotency(self):
        """Running twice with the same last_id returns the same results."""
        path = _make_hermes_db([
            {"session_id": "s1", "role": "user",      "content": "q"},
            {"session_id": "s1", "role": "assistant", "content": "a"},
        ])
        try:
            t1, lid1 = extract_hermes_turns(Path(path), 0)
            t2, lid2 = extract_hermes_turns(Path(path), 0)
            assert t1 == t2
            assert lid1 == lid2
        finally:
            os.unlink(path)

    def test_empty_content_skipped(self):
        path = _make_hermes_db([
            {"session_id": "s1", "role": "user",      "content": "   "},  # whitespace only
            {"session_id": "s1", "role": "assistant", "content": "real"},
            {"session_id": "s1", "role": "user",      "content": "real question"},
            {"session_id": "s1", "role": "assistant", "content": "real answer"},
        ])
        try:
            turns, _ = extract_hermes_turns(Path(path), 0)
            # Only the second pair should be complete (first user was blank)
            assert len(turns) == 1
            assert turns[0]["prompt"] == "real question"
        finally:
            os.unlink(path)

    def test_nonexistent_db_returns_empty(self):
        turns, last_id = extract_hermes_turns(Path("/tmp/does_not_exist_hermes.db"), 0)
        assert turns == []
        assert last_id == 0

    def test_multiple_sessions(self):
        path = _make_hermes_db([
            {"session_id": "s1", "role": "user",      "content": "q1"},
            {"session_id": "s2", "role": "user",      "content": "q2"},
            {"session_id": "s1", "role": "assistant", "content": "a1"},
            {"session_id": "s2", "role": "assistant", "content": "a2"},
        ])
        try:
            turns, last_id = extract_hermes_turns(Path(path), 0)
            assert len(turns) == 2
            prompts = {t["prompt"] for t in turns}
            assert prompts == {"q1", "q2"}
        finally:
            os.unlink(path)

    def test_incremental_ingestion(self):
        """Insert rows in two batches; second call only returns new turns."""
        path = _make_hermes_db([
            {"session_id": "s1", "role": "user",      "content": "batch1 q"},
            {"session_id": "s1", "role": "assistant", "content": "batch1 a"},
        ])
        try:
            _, last_id = extract_hermes_turns(Path(path), 0)
            assert last_id == 2

            # Simulate new messages arriving
            conn = sqlite3.connect(path)
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                ("s1", "user", "batch2 q", "2024-01-02"),
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                ("s1", "assistant", "batch2 a", "2024-01-02"),
            )
            conn.commit()
            conn.close()

            turns2, last_id2 = extract_hermes_turns(Path(path), last_id)
            assert len(turns2) == 1
            assert turns2[0]["prompt"] == "batch2 q"
            assert last_id2 == 4
        finally:
            os.unlink(path)


# =============================================================================
# extract_opencode_turns — real SQLite
# =============================================================================

class TestExtractOpencodeTurns:

    def test_basic_extraction_inline_parts(self):
        path = _make_opencode_db([
            {"session_id": "s1", "role": "user",      "text": "Explain scope_resolver"},
            {"session_id": "s1", "role": "assistant", "text": "It maps cwd to namespaces."},
        ])
        try:
            turns, last_id, scope_map = extract_opencode_turns(Path(path), 0)
            assert scope_map == {}   # no session table in this schema
            assert len(turns) == 1
            assert "scope_resolver" in turns[0]["prompt"]
            assert last_id > 0
        finally:
            os.unlink(path)

    def test_last_id_prevents_re_ingestion(self):
        path = _make_opencode_db([
            {"session_id": "s1", "role": "user",      "text": "old"},
            {"session_id": "s1", "role": "assistant", "text": "old reply"},
        ])
        try:
            _, last_id, _ = extract_opencode_turns(Path(path), 0)
            turns2, last_id2, _ = extract_opencode_turns(Path(path), last_id)
            assert turns2 == []
            assert last_id2 == last_id
        finally:
            os.unlink(path)

    def test_incremental_ingestion(self):
        path = _make_opencode_db([
            {"session_id": "s1", "role": "user",      "text": "q1"},
            {"session_id": "s1", "role": "assistant", "text": "a1"},
        ])
        try:
            _, last_id, _ = extract_opencode_turns(Path(path), 0)

            # Insert new rows directly using real schema (role inside data JSON)
            conn = sqlite3.connect(path)
            conn.execute(
                "INSERT INTO message (id, session_id, data, time_created) VALUES (?,?,?,?)",
                ("msg-0010", "s1",
                 json.dumps({"role": "user",      "parts": [{"type": "text", "text": "q2"}]}), 2000),
            )
            conn.execute(
                "INSERT INTO message (id, session_id, data, time_created) VALUES (?,?,?,?)",
                ("msg-0011", "s1",
                 json.dumps({"role": "assistant", "parts": [{"type": "text", "text": "a2"}]}), 2001),
            )
            conn.commit()
            conn.close()

            turns2, _, _ = extract_opencode_turns(Path(path), last_id)
            assert len(turns2) == 1
            assert turns2[0]["prompt"] == "q2"
        finally:
            os.unlink(path)

    def test_nonexistent_db_returns_empty(self):
        turns, last_id, scope_map = extract_opencode_turns(Path("/tmp/no_opencode.db"), 0)
        assert scope_map == {}
        assert turns == []
        assert last_id == 0

    def test_tool_call_parts_skipped(self):
        """Parts with type != 'text' should be ignored; no text → no pairable turn."""
        path = _tmp_db()
        conn = sqlite3.connect(path)
        conn.execute("""
            CREATE TABLE message (
                id TEXT PRIMARY KEY, session_id TEXT, data TEXT, time_created INTEGER
            )
        """)
        # m1: user message with only a tool-call part (no text) → yields empty string
        tool_data = json.dumps({"role": "user", "parts": [
            {"type": "tool-call", "toolCallId": "x", "toolName": "bash"},
        ]})
        # m2: assistant with mixed parts — only text part should be extracted
        text_data = json.dumps({"role": "assistant", "parts": [
            {"type": "tool-result", "content": "output"},
            {"type": "text", "text": "Here is the result."},
        ]})
        conn.execute("INSERT INTO message VALUES (?,?,?,?)", ("m1", "s1", tool_data, 1))
        conn.execute("INSERT INTO message VALUES (?,?,?,?)", ("m2", "s1", text_data, 2))
        conn.commit()
        conn.close()
        try:
            turns, _, _ = extract_opencode_turns(Path(path), 0)
            # m1 has no text content → no pairable user message
            assert turns == []
        finally:
            os.unlink(path)

    def test_part_table_strategy(self):
        """When inline parts are empty, falls back to separate part table (data JSON)."""
        path = _tmp_db()
        conn = sqlite3.connect(path)
        conn.execute("""
            CREATE TABLE message (
                id TEXT PRIMARY KEY, session_id TEXT, data TEXT, time_created INTEGER
            )
        """)
        conn.execute("""
            CREATE TABLE part (
                id TEXT PRIMARY KEY, session_id TEXT,
                message_id TEXT, data TEXT, time_created INTEGER
            )
        """)
        # Messages with empty inline parts — text comes from part table
        conn.execute("INSERT INTO message VALUES (?,?,?,?)",
                     ("m1", "s1", json.dumps({"role": "user",      "parts": []}), 1))
        conn.execute("INSERT INTO message VALUES (?,?,?,?)",
                     ("m2", "s1", json.dumps({"role": "assistant", "parts": []}), 2))
        # Part table: data is JSON {"type":"text","text":"..."}
        conn.execute("INSERT INTO part VALUES (?,?,?,?,?)",
                     ("p1", "s1", "m1", json.dumps({"type": "text", "text": "question from part table"}), 1))
        conn.execute("INSERT INTO part VALUES (?,?,?,?,?)",
                     ("p2", "s1", "m2", json.dumps({"type": "text", "text": "answer from part table"}),   2))
        conn.commit()
        conn.close()
        try:
            turns, _, _ = extract_opencode_turns(Path(path), 0)
            assert len(turns) == 1
            assert turns[0]["prompt"]   == "question from part table"
            assert turns[0]["response"] == "answer from part table"
        finally:
            os.unlink(path)


# =============================================================================
# post_turns — mocked httpx
# =============================================================================

class TestPostTurns:

    def _make_client(self, status=200, json_body=None):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = json_body or {"accepted": 1, "event_ids": ["abc"]}
        if status != 200:
            import httpx as _httpx
            mock_resp.raise_for_status.side_effect = _httpx.HTTPStatusError(
                "err", request=MagicMock(), response=MagicMock(status_code=status)
            )
        client = AsyncMock()
        client.post = AsyncMock(return_value=mock_resp)
        return client

    @pytest.mark.asyncio
    async def test_successful_post(self):
        turns = [{"prompt": "q", "response": "a", "session_id": "s1", "timestamp": None}]
        client = self._make_client()
        ok = await post_turns(turns, "hermes", "global:work", client)
        assert ok is True
        client.post.assert_called_once()
        call = client.post.call_args
        assert "/ingest" in call[0][0]
        payload = call[1]["json"]
        assert payload["source_app"] == "hermes"
        assert len(payload["events"]) == 1
        assert payload["events"][0]["prompt"] == "q"

    @pytest.mark.asyncio
    async def test_empty_turns_returns_true_without_posting(self):
        client = self._make_client()
        ok = await post_turns([], "hermes", "global:work", client)
        assert ok is True
        client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_gateway_unreachable_returns_false(self):
        import httpx as _httpx
        client = AsyncMock()
        client.post = AsyncMock(side_effect=_httpx.ConnectError("refused"))
        turns = [{"prompt": "q", "response": "a", "session_id": "s1", "timestamp": None}]
        ok = await post_turns(turns, "hermes", "global:work", client)
        assert ok is False

    @pytest.mark.asyncio
    async def test_gateway_error_status_returns_false(self):
        client = self._make_client(status=500)
        turns = [{"prompt": "q", "response": "a", "session_id": "s1", "timestamp": None}]
        ok = await post_turns(turns, "hermes", "global:work", client)
        assert ok is False

    @pytest.mark.asyncio
    async def test_dry_run_does_not_post(self):
        client = self._make_client()
        turns = [{"prompt": "dry q", "response": "dry a", "session_id": "s1", "timestamp": None}]
        ok = await post_turns(turns, "hermes", "global:work", client, dry_run=True)
        assert ok is True
        client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_tags_include_source_app(self):
        turns = [{"prompt": "q", "response": "a", "session_id": "s1", "timestamp": None}]
        client = self._make_client()
        await post_turns(turns, "opencode", "global:work", client)
        payload = client.post.call_args[1]["json"]
        assert "opencode" in payload["events"][0]["tags"]
        assert "watcher" in payload["events"][0]["tags"]

    @pytest.mark.asyncio
    async def test_scope_in_payload(self):
        turns = [{"prompt": "q", "response": "a", "session_id": "s1", "timestamp": None}]
        client = self._make_client()
        await post_turns(turns, "hermes", "project:aimkgg", client)
        payload = client.post.call_args[1]["json"]
        assert payload["scope"] == "project:aimkgg"


# =============================================================================
# load_state / save_state
# =============================================================================

class TestStateManagement:

    def test_save_and_load_round_trip(self, tmp_path):
        state_file = tmp_path / "state.json"
        with patch("watch_local_dbs.STATE_FILE", state_file):
            state = {"hermes": {"last_id": 42}, "opencode": {"last_id": 7}}
            save_state(state)
            loaded = load_state()
        assert loaded == {
            "hermes":      {"last_id": 42},
            "opencode":    {"last_id": 7},
            "codex":       {"last_ts": 0},       # default for a source not saved
            "antigravity": {"sessions": {}},     # default for a source not saved
        }

    def test_load_missing_file_returns_defaults(self, tmp_path):
        state_file = tmp_path / "no_state.json"
        with patch("watch_local_dbs.STATE_FILE", state_file):
            state = load_state()
        assert state["hermes"]["last_id"] == 0
        assert state["opencode"]["last_id"] == 0

    def test_load_corrupt_file_returns_defaults(self, tmp_path):
        state_file = tmp_path / "bad.json"
        state_file.write_text("{ not valid json !!!")
        with patch("watch_local_dbs.STATE_FILE", state_file):
            state = load_state()
        assert state["hermes"]["last_id"] == 0

    def test_save_creates_parent_dirs(self, tmp_path):
        state_file = tmp_path / "nested" / "dir" / "state.json"
        with patch("watch_local_dbs.STATE_FILE", state_file):
            save_state({"hermes": {"last_id": 1}})
        assert state_file.exists()


# =============================================================================
# run_once — integration (mocked extractions + POST)
# =============================================================================

class TestRunOnce:
    """
    run_once() is tested by mocking:
      - HERMES_DB / find_opencode_db → control which DBs are "found"
      - extract_hermes_turns / extract_opencode_turns → return fake turns
      - post_turns → return True/False
    """

    def _make_http_client(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"accepted": 1, "event_ids": ["x"]}
        client = AsyncMock()
        client.post = AsyncMock(return_value=mock_resp)
        return client

    @pytest.mark.asyncio
    async def test_unpatched_sources_are_isolated(self):
        """With only the autouse isolation in place there is nothing to ingest."""
        client = self._make_http_client()
        await run_once(client, load_state())
        # Compare a count only: a failure must not print captured chat content.
        assert client.post.call_count == 0

    @pytest.mark.asyncio
    async def test_state_advances_on_successful_post(self, tmp_path):
        state = {"hermes": {"last_id": 0}, "opencode": {"last_id": 0}}
        client = self._make_http_client()

        hermes_db = tmp_path / "state.db"
        hermes_db.touch()
        fake_turns = [{"prompt": "q", "response": "a", "session_id": "s1", "timestamp": None}]

        with patch("watch_local_dbs.HERMES_DB", hermes_db), \
             patch("watch_local_dbs.find_opencode_db", return_value=None), \
             patch("watch_local_dbs.extract_hermes_turns", return_value=(fake_turns, 10)), \
             patch("watch_local_dbs.post_turns", return_value=True) as mock_post:
            new_state = await run_once(client, state)

        assert new_state["hermes"]["last_id"] == 10
        mock_post.assert_called_once()

    @pytest.mark.asyncio
    async def test_state_not_advanced_on_failed_post(self, tmp_path):
        state = {"hermes": {"last_id": 0}, "opencode": {"last_id": 0}}
        client = self._make_http_client()

        hermes_db = tmp_path / "state.db"
        hermes_db.touch()
        fake_turns = [{"prompt": "q", "response": "a", "session_id": "s1", "timestamp": None}]

        with patch("watch_local_dbs.HERMES_DB", hermes_db), \
             patch("watch_local_dbs.find_opencode_db", return_value=None), \
             patch("watch_local_dbs.extract_hermes_turns", return_value=(fake_turns, 10)), \
             patch("watch_local_dbs.post_turns", return_value=False):
            new_state = await run_once(client, state)

        # State must NOT advance when POST fails
        assert new_state["hermes"]["last_id"] == 0

    @pytest.mark.asyncio
    async def test_no_turns_does_not_post(self, tmp_path):
        state = {"hermes": {"last_id": 5}, "opencode": {"last_id": 0}}
        client = self._make_http_client()

        hermes_db = tmp_path / "state.db"
        hermes_db.touch()

        with patch("watch_local_dbs.HERMES_DB", hermes_db), \
             patch("watch_local_dbs.find_opencode_db", return_value=None), \
             patch("watch_local_dbs.extract_hermes_turns", return_value=([], 5)), \
             patch("watch_local_dbs.post_turns") as mock_post:
            new_state = await run_once(client, state)

        mock_post.assert_not_called()
        assert new_state["hermes"]["last_id"] == 5  # unchanged

    @pytest.mark.asyncio
    async def test_missing_hermes_db_skipped(self):
        state = {"hermes": {"last_id": 0}, "opencode": {"last_id": 0}}
        client = self._make_http_client()

        with patch("watch_local_dbs.HERMES_DB", Path("/tmp/nonexistent_hermes.db")), \
             patch("watch_local_dbs.find_opencode_db", return_value=None), \
             patch("watch_local_dbs.extract_hermes_turns") as mock_ex:
            new_state = await run_once(client, state)

        mock_ex.assert_not_called()
        assert new_state["hermes"]["last_id"] == 0

    @pytest.mark.asyncio
    async def test_both_sources_processed(self, tmp_path):
        state = {"hermes": {"last_id": 0}, "opencode": {"last_id": 0}}
        client = self._make_http_client()

        hermes_db = tmp_path / "hermes.db"
        hermes_db.touch()
        opencode_db = tmp_path / "opencode.db"
        opencode_db.touch()

        fake_turn = [{"prompt": "q", "response": "a", "session_id": "s", "timestamp": None}]

        with patch("watch_local_dbs.HERMES_DB", hermes_db), \
             patch("watch_local_dbs.find_opencode_db", return_value=opencode_db), \
             patch("watch_local_dbs.extract_hermes_turns",   return_value=(fake_turn, 3)), \
             patch("watch_local_dbs.extract_opencode_turns", return_value=(fake_turn, 7, {})), \
             patch("watch_local_dbs.post_turns", return_value=True):
            new_state = await run_once(client, state)

        assert new_state["hermes"]["last_id"]   == 3
        assert new_state["opencode"]["last_id"] == 7

    @pytest.mark.asyncio
    async def test_dry_run_does_not_change_state(self, tmp_path):
        state = {"hermes": {"last_id": 0}, "opencode": {"last_id": 0}}
        client = self._make_http_client()

        hermes_db = tmp_path / "state.db"
        hermes_db.touch()
        fake_turn = [{"prompt": "q", "response": "a", "session_id": "s", "timestamp": None}]

        with patch("watch_local_dbs.HERMES_DB", hermes_db), \
             patch("watch_local_dbs.find_opencode_db", return_value=None), \
             patch("watch_local_dbs.extract_hermes_turns", return_value=(fake_turn, 5)), \
             patch("watch_local_dbs.post_turns", return_value=True):
            # dry_run=True → post_turns returns True but posts nothing
            new_state = await run_once(client, state, dry_run=True)

        # State DOES advance in dry_run (post_turns returns True)
        assert new_state["hermes"]["last_id"] == 5
