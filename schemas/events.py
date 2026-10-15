"""
Pydantic v2 models for the SQLite transcript store and the /chat, /ingest API surface.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_uuid() -> str:
    return str(uuid.uuid4())


# ── Inbound request to POST /chat ──────────────────────────────────────────────

class ChatRequest(BaseModel):
    prompt: str = Field(..., description="The user prompt to be memory-augmented and forwarded")
    agent_id: str = Field(..., description="Identifier of the calling agent/tool instance")
    app_id: str = Field(..., description="Registered app name (must exist in config/apps.yaml)")
    scope: str = Field(..., description="Primary scope string, e.g. 'project:aimkgg' or 'global:work'")
    cwd: str | None = Field(None, description="Working directory of the calling tool, used for scope resolution")
    session_id: str = Field(default_factory=_new_uuid, description="Session identifier (caller may supply or gateway generates)")
    target_model: str = Field("llama3.2:latest", description="Target model name (resolved via config/models.yaml)")
    tags: list[str] = Field(default_factory=list, description="Optional caller-supplied tags for this turn")
    conversation_id: str | None = Field(None, description="Optional parent conversation ID for multi-turn threading")


class ChatResponse(BaseModel):
    response: str
    event_id: str
    memory_context_used: MemoryContextStats
    latency_ms: LatencyStats


class MemoryContextStats(BaseModel):
    facts: int = 0
    nodes: int = 0
    episodes: int = 0
    snippets: int = 0


class LatencyStats(BaseModel):
    retrieval_ms: int = 0
    model_ms: int = 0
    total_ms: int = 0


# ── Inbound request to POST /ingest ───────────────────────────────────────────

class RawTurn(BaseModel):
    timestamp: str = Field(default_factory=_now_utc)
    prompt: str
    response: str
    session_id: str = Field(default_factory=_new_uuid)
    agent_id: str | None = None
    tags: list[str] = Field(default_factory=list)


class IngestRequest(BaseModel):
    source_app: str
    scope: str
    events: list[RawTurn]


class IngestResponse(BaseModel):
    accepted: int
    event_ids: list[str]


# ── POST /retrieve (context-only, no model call) ───────────────────────────────

class RetrieveRequest(BaseModel):
    prompt: str
    scope: str
    app_id: str = "unknown"
    cwd: str | None = None


class RetrieveResponse(BaseModel):
    context_block: str
    memory_context_used: MemoryContextStats
    latency_ms: int


# ── SQLite event row (internal) ────────────────────────────────────────────────

class EventRecord(BaseModel):
    event_id: str = Field(default_factory=_new_uuid)
    timestamp: str = Field(default_factory=_now_utc)
    user_id: str | None = None
    agent_id: str | None = None
    app_id: str | None = None
    session_id: str | None = None
    conversation_id: str | None = None
    scope: str | None = None
    cwd: str | None = None
    prompt: str
    response: str
    model_used: str | None = None
    attachments: list[Any] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    extracted: bool = False
    # Injection telemetry — set only for /chat and /retrieve requests
    request_type: str | None = None          # "chat" | "retrieve" | "ingest" | None
    mem_facts: int = 0                        # facts injected into context
    mem_nodes: int = 0                        # entity nodes injected
    mem_episodes: int = 0                     # episode summaries injected
    mem_snippets: int = 0                     # transcript snippets injected
    retrieval_ms: int | None = None           # None = not a retrieval request
    event_summary: str | None = None          # Ollama-generated summary, set at ingest time
    content_hash: str | None = None           # sha256(app_id|session_id|prompt|response) — real dedup key

    model_config = ConfigDict(from_attributes=True)


class SessionRecord(BaseModel):
    session_id: str = Field(default_factory=_new_uuid)
    app_id: str | None = None
    scope: str | None = None
    started_at: str = Field(default_factory=_now_utc)
    ended_at: str | None = None
    summary: str | None = None
    event_count: int = 0
