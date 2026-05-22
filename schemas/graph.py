"""
Pydantic v2 models for the knowledge graph node types, relationships,
and the context packet returned by the retriever layer.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Enumerations ───────────────────────────────────────────────────────────────

class NodeType(str, Enum):
    USER = "User"
    AGENT = "Agent"
    APP = "App"
    CONVERSATION = "Conversation"
    EPISODE = "Episode"
    PROJECT = "Project"
    REPOSITORY = "Repository"
    FILE = "File"
    ENTITY = "Entity"
    PREFERENCE = "Preference"
    DECISION = "Decision"
    TASK = "Task"
    CONCEPT = "Concept"
    FACT = "Fact"


class RelationshipType(str, Enum):
    USED_AGENT = "USED_AGENT"
    STARTED_IN_APP = "STARTED_IN_APP"
    BELONGS_TO_PROJECT = "BELONGS_TO_PROJECT"
    MENTIONS = "MENTIONS"
    PREFERS = "PREFERS"
    DECIDED = "DECIDED"
    RELATES_TO = "RELATES_TO"
    DEPENDS_ON = "DEPENDS_ON"
    DERIVED_FROM = "DERIVED_FROM"
    ANSWERED_WITH = "ANSWERED_WITH"
    SUPERSEDES = "SUPERSEDES"


class MemoryClassification(str, Enum):
    PREFERENCE = "preference"
    DECISION = "decision"
    ENTITY = "entity"
    FACT = "fact"
    EPHEMERAL = "ephemeral"
    TASK = "task"
    CONCEPT = "concept"


# ── Graph node models ──────────────────────────────────────────────────────────

class GraphNode(BaseModel):
    """Generic graph node returned from Graphiti search_nodes."""
    node_id: str
    node_type: str = "Entity"
    name: str
    summary: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)
    group_id: str | None = None          # Graphiti namespace
    created_at: str | None = None
    confidence: float = 1.0


class GraphFact(BaseModel):
    """A fact/edge returned from Graphiti search_facts."""
    fact_id: str
    claim: str
    source_node_id: str | None = None
    target_node_id: str | None = None
    relation_type: str | None = None
    group_id: str | None = None
    valid_at: str | None = None
    invalid_at: str | None = None        # set when superseded
    confidence: float = 1.0


class GraphEpisode(BaseModel):
    """An episode (conversation turn summary) stored in Graphiti."""
    episode_id: str
    summary: str
    group_id: str
    source_app: str | None = None
    timestamp: str = Field(default_factory=_now_utc)
    confidence: float = 1.0


# ── Context packet (output of retriever, input to context_builder) ─────────────

class ContextPacket(BaseModel):
    """
    Assembled context from the retriever layer.
    Passed to context_builder.py to produce the injected prompt block.
    """
    scope: str
    facts: list[GraphFact] = Field(default_factory=list)
    nodes: list[GraphNode] = Field(default_factory=list)
    episodes: list[GraphEpisode] = Field(default_factory=list)
    snippets: list[str] = Field(default_factory=list)   # raw text from SQLite semantic search
    retrieval_latency_ms: int = 0

    @property
    def total_items(self) -> int:
        return len(self.facts) + len(self.nodes) + len(self.episodes) + len(self.snippets)


# ── Extraction input/output ────────────────────────────────────────────────────

class ExtractedEntity(BaseModel):
    name: str
    entity_type: NodeType
    description: str | None = None
    confidence: float = 0.8
    source_event_id: str | None = None


class ExtractedFact(BaseModel):
    claim: str
    classification: MemoryClassification
    subject_entity: str | None = None
    object_entity: str | None = None
    confidence: float = 0.7
    source_event_id: str | None = None


class ExtractionResult(BaseModel):
    event_id: str
    entities: list[ExtractedEntity] = Field(default_factory=list)
    facts: list[ExtractedFact] = Field(default_factory=list)
    episode_summary: str | None = None
    group_id: str | None = None
