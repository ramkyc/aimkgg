# AI Memory Knowledge Graph Gateway — Product Requirements Document

## Executive Summary

This document defines the requirements, architecture, data model, and build roadmap for a **local-first AI Memory Gateway** for macOS. The system captures every conversation the user has with any AI agent or model running on their Mac, stores it in a temporally aware knowledge graph, and ensures that all future AI requests are first grounded in that accumulated memory before any model generates a response.

The core principle is **memory-first routing**: no AI model on the Mac answers a prompt without first consulting the shared knowledge graph. This transforms isolated, stateless interactions into a continuously learning, context-aware personal AI memory layer.

---

## 1. Problem Statement

### 1.1 Current Situation

When using multiple AI tools on a Mac — terminal agents, coding assistants such as Cursor or VS Code, local LLM runners such as Ollama or LM Studio, and chat interfaces — each tool operates in complete isolation. None of them have access to decisions, preferences, architectural choices, or context established in other tools or earlier sessions.

### 1.2 Core Problems

- **No shared memory**: Each AI agent starts from scratch for every session.
- **No cross-tool continuity**: Insights from one agent are invisible to all others.
- **No personal context grounding**: Models do not know the user's preferences, projects, or past decisions unless the user re-explains every time.
- **Knowledge loss**: Valuable reasoning, decisions, and discoveries from AI conversations are never captured in a retrievable form.
- **Wasted context window**: Users spend large portions of every session re-establishing context that already exists in past conversations.

### 1.3 Desired Outcome

A single, unified knowledge graph that grows continuously from all AI interactions on the Mac, and a routing layer that ensures every new AI request is pre-loaded with relevant memory before the model generates a response.

---

## 2. Goals and Non-Goals

### 2.1 Goals

- Intercept or capture all AI conversations from supported local tools.
- Extract structured entities, facts, relations, and episodes from those conversations.
- Store them in a persistent, queryable knowledge graph.
- Retrieve relevant context before every new AI model invocation.
- Inject retrieved context into the prompt so the model is grounded in personal memory first.
- Work entirely on the user's Mac with no required cloud services.
- Support incremental expansion to more AI tools over time.

### 2.2 Non-Goals (Version 1)

- Universal interception of all apps on macOS (closed-source apps without hooks cannot be forced).
- Replacing the AI models themselves.
- Providing a new chat UI.
- Synchronising memory across multiple devices in v1.
- Real-time streaming memory updates during generation.
- Extension of the tool to other platforms like Windows / Linux will come in later versions

---

## 3. Users and Context

### 3.1 Primary User

A technically capable individual who uses multiple AI tools daily on a single Mac and wants continuity, context-awareness, and compounding personal memory across all of those tools.

### 3.2 Use Context

- Heavy daily use of local and cloud AI models for coding, writing, research, planning, and personal knowledge management.
- Runs multiple AI agents, assistants, and tools that each have independent memory or no memory at all.
- Values privacy: all data stays local.
- Comfortable running services, editing config files, and working with CLIs.

---

## 4. System Architecture

### 4.1 High-Level Design

The system consists of four cooperating layers:

```
┌──────────────────────────────────────────────────────────┐
│               Mac AI Tools / Agents                      │
│  Claude Desktop, Cursor, VS Code, Ollama CLI, LM Studio  │
│  terminal agents, custom scripts, MCP-compatible apps,   |
|  Google's Antigravity, Hermes, OpenCode etc.             │
└─────────────────────┬────────────────────────────────────┘
                      │  All supported prompts route here first
                      ▼
┌──────────────────────────────────────────────────────────┐
│           Local Memory Gateway  (localhost:8000)         │
│                                                          │
│  1. Receive request + metadata                           │
│  2. Detect scope (project / app / global)                │
│  3. Query knowledge graph for relevant context           │
│  4. Assemble augmented prompt                            │
│  5. Forward to target model                              │
│  6. Receive response                                     │
│  7. Store raw turn (sync)                                │
│  8. Queue memory extraction (async)                      │
└──────────┬─────────────────────────┬─────────────────────┘
           │                         │
           ▼                         ▼
┌──────────────────┐     ┌───────────────────────────────┐
│  KG Retrieval    │     │  Transcript Store              │
│  Graphiti +      │     │  SQLite: raw events,           │
│  Neo4j           │     │  sessions, attachments         │
│  facts / nodes / │     │  provenance, full text         │
│  episodes        │     └───────────────────────────────┘
└──────────┬───────┘
           ▼
┌──────────────────────────────────────────────────────────┐
│         Knowledge Graph  (Neo4j, local)                  │
│  Entities / Relations / Episodes / Facts / Preferences   │
│  Namespaced by project, app, scope                       │
└──────────────────────────────────────────────────────────┘
```

### 4.2 Component Summary

| Component | Technology | Role |
|---|---|---|
| Gateway API | Python + FastAPI | Intercepts requests, orchestrates retrieval and forwarding |
| Graph Memory | Graphiti + Neo4j | Temporally aware knowledge graph storage and retrieval [cite:2] |
| Transcript Store | SQLite | Raw event log, provenance, full conversation archive |
| Embeddings | Local or OpenAI-compatible | Semantic similarity for episode and snippet retrieval |
| Model Execution | Ollama / LM Studio / vLLM | Local model endpoint called after memory injection |
| Connectors | MCP + wrappers | Bridges between AI tools and the gateway [cite:4] |
| Extraction Worker | Python async queue | Extracts entities/facts from raw transcripts into the graph |
| Admin Dashboard | Simple HTML/JS | View graph contents, memory health, and ingestion logs |

---

## 5. Core Components

### 5.1 Local Memory Gateway

The gateway is a FastAPI service running persistently on `localhost:8000`. It is the single point of entry for all supported AI requests.

**Responsibilities:**
- Accept structured requests from connectors.
- Detect the active scope using project path, app identity, and session metadata.
- Query the knowledge graph and transcript store for relevant context.
- Assemble a context-enriched prompt.
- Forward to the target local or remote model.
- Store the completed interaction.
- Trigger async memory extraction.

**Key design rule**: The gateway must never call a model without first attempting graph retrieval. If retrieval fails or times out, it falls through with an empty context rather than blocking the request.

### 5.2 Graphiti Knowledge Graph Engine

Graphiti is used as the graph memory layer because it is purpose-built for temporally aware AI agent memory, supports incremental episode ingestion, hybrid search, and an MCP server for assistant integration [cite:2].

**Graphiti capabilities used:**
- `add_episode`: Ingest a conversation turn or session summary as a new episode.
- `search_nodes`: Retrieve entities matching a query.
- `search_facts`: Retrieve factual claims relevant to the current prompt.
- `get_episodes`: Retrieve recent episodes from a given scope.

**Namespace strategy using `group_id`:**

| Namespace | Contents |
|---|---|
| `global:personal` | Preferences, long-term goals, personal context |
| `global:work` | Work habits, team context, recurring decisions |
| `project:<repo-name>` | Per-project entities, architecture, tasks, files |
| `app:<tool-name>` | Tool-specific context, settings, usage patterns |
| `session:<id>` | Temporary short-term session memory |

### 5.3 SQLite Transcript Store

Every interaction is written synchronously to SQLite before the async extraction queue runs.

**Schema:**

```sql
CREATE TABLE events (
  event_id       TEXT PRIMARY KEY,
  timestamp      TEXT NOT NULL,
  user_id        TEXT,
  agent_id       TEXT,
  app_id         TEXT,
  session_id     TEXT,
  conversation_id TEXT,
  scope          TEXT,
  cwd            TEXT,
  prompt         TEXT,
  response       TEXT,
  model_used     TEXT,
  attachments    TEXT,  -- JSON array
  tags           TEXT,  -- JSON array
  extracted      INTEGER DEFAULT 0
);

CREATE TABLE sessions (
  session_id     TEXT PRIMARY KEY,
  app_id         TEXT,
  scope          TEXT,
  started_at     TEXT,
  ended_at       TEXT,
  summary        TEXT,
  event_count    INTEGER DEFAULT 0
);
```

### 5.4 Memory Extraction Worker

An async worker processes events flagged `extracted = 0` and performs structured extraction into the knowledge graph.

**Extraction pipeline steps:**
1. Chunk the raw prompt and response into logical segments.
2. Classify each segment: preference, decision, entity reference, task, concept, fact, or ephemeral.
3. Extract entities with type, name, and source.
4. Extract relations between entities.
5. Assign confidence scores based on repetition and context.
6. Write to Graphiti via `add_episode`.
7. Mark event as extracted in SQLite.

**Memory classification rules:**

| Type | Trigger | Storage |
|---|---|---|
| Preference | Same preference stated 2+ times | Stable `Preference` node |
| Decision | Architecture, tool, or design choice | `Decision` node with rationale |
| Entity | Named project, repo, file, tool, person | `Entity` node with properties |
| Fact | Verifiable claim with source | `Fact` node with confidence |
| Ephemeral | One-off speculation or question | Low-confidence observation only |
| Task | Action item mentioned | `Task` node linked to project |
| Concept | Recurring technical idea | `Concept` node with related entities |

---

## 6. Knowledge Graph Data Model

### 6.1 Node Types

| Node Type | Key Properties |
|---|---|
| `User` | user_id, name, timezone |
| `Agent` | agent_id, tool_name, model_used |
| `App` | app_id, version, platform |
| `Conversation` | conversation_id, session_id, scope, start_time |
| `Episode` | episode_id, summary, timestamp, confidence, source_app |
| `Project` | project_id, name, repo_path, language, status |
| `Repository` | repo_id, name, remote_url, local_path |
| `File` | file_id, name, path, type |
| `Entity` | entity_id, type, name, description |
| `Preference` | preference_id, category, value, first_seen, last_confirmed |
| `Decision` | decision_id, summary, rationale, context, timestamp |
| `Task` | task_id, description, status, linked_project |
| `Concept` | concept_id, name, description, domain |
| `Fact` | fact_id, claim, confidence, source_event_id |

### 6.2 Relationship Types

| Relationship | From | To | Meaning |
|---|---|---|---|
| `USED_AGENT` | User | Agent | User used this agent in a session |
| `STARTED_IN_APP` | Conversation | App | Conversation originated in this app |
| `BELONGS_TO_PROJECT` | Episode / File / Task | Project | Scoped to this project |
| `MENTIONS` | Episode | Entity | Episode references this entity |
| `PREFERS` | User | Preference | User has expressed this preference |
| `DECIDED` | User | Decision | User made this decision |
| `RELATES_TO` | Concept | Concept | Concepts are related |
| `DEPENDS_ON` | Project | Repository | Project has this dependency |
| `DERIVED_FROM` | Fact | Episode | Fact was extracted from this episode |
| `ANSWERED_WITH` | Episode | Fact | Response used this fact |
| `SUPERSEDES` | Fact | Fact | Newer fact updates an older one |

---

## 7. Request Lifecycle (Step-by-Step)

### Step 1: Request Arrives at Gateway

A connector sends a structured request to `POST /chat`:

```json
{
  "prompt": "Continue the retrieval pipeline design we discussed",
  "agent_id": "cursor-agent",
  "app_id": "cursor",
  "scope": "project:ai-memory-gateway",
  "cwd": "/Users/ramakrishna/projects/ai-memory-gateway",
  "session_id": "sess_20260514_001",
  "target_model": "qwen3-coder:32b",
  "tags": ["architecture", "retrieval"]
}
```

### Step 2: Scope Detection

The gateway determines which memory namespaces to search:
1. `project:ai-memory-gateway` (primary)
2. `app:cursor` (secondary)
3. `global:work` (tertiary, if confidence is high)

### Step 3: Parallel Context Retrieval

Three retrieval calls run in parallel:
- **Graph facts**: `search_facts(query=prompt, group_id=scope, limit=8)`
- **Graph nodes**: `search_nodes(query=prompt, group_id=scope, limit=6)`
- **Recent episodes**: `get_episodes(group_id=scope, last_n=5)`
- **Semantic snippets**: Embedding similarity search against SQLite transcript store

### Step 4: Context Packet Assembly

Retrieved results are assembled into a compact context block:

```
[MEMORY CONTEXT]
Known facts:
- User prefers local-first architecture with Neo4j backend
- Graphiti is the selected graph memory layer
- FastAPI is being used for the local gateway
- Retrieval must complete before any model response

Active project: ai-memory-gateway
Related files: gateway/main.py, retriever/graph_client.py

Recent sessions:
- Discussed PRD structure and component design (May 14)
- Compared Graphiti vs Basic Memory for graph engine (May 14)
[END MEMORY CONTEXT]
```

### Step 5: Prompt Assembly

The model receives an augmented system prompt:

```
System:
You are assisting the user with their personal AI Memory Gateway project.
Always prioritise the retrieved memory context provided below over any 
general assumptions. If the context contradicts your default knowledge, 
defer to the context.

[MEMORY CONTEXT]
<assembled context from Step 4>
[END MEMORY CONTEXT]

User:
<original prompt>
```

### Step 6: Model Invocation

The enriched prompt is forwarded to the target model via its local API endpoint (e.g., Ollama at `localhost:11434`).

### Step 7: Synchronous Write-Back

The complete turn (prompt, response, metadata) is written to SQLite `events` table immediately.

### Step 8: Async Extraction

The event ID is placed on a background extraction queue. The extraction worker processes it asynchronously, extracting entities, facts, and relations, then writes them to the graph via Graphiti.

---

## 8. API Specification

### 8.1 `POST /chat`

Main request endpoint used by all connectors.

**Request body:**
```json
{
  "prompt": "string",
  "agent_id": "string",
  "app_id": "string",
  "scope": "string",
  "cwd": "string (optional)",
  "session_id": "string",
  "target_model": "string",
  "tags": ["string"]
}
```

**Response:**
```json
{
  "response": "string",
  "event_id": "string",
  "memory_context_used": {
    "facts": 4,
    "nodes": 3,
    "episodes": 5,
    "snippets": 2
  },
  "latency_ms": {
    "retrieval": 120,
    "model": 1840,
    "total": 1960
  }
}
```

### 8.2 `POST /ingest`

Bulk import of past conversation transcripts.

**Request body:**
```json
{
  "source_app": "string",
  "scope": "string",
  "events": [
    {
      "timestamp": "ISO8601",
      "prompt": "string",
      "response": "string",
      "session_id": "string"
    }
  ]
}
```

### 8.3 `POST /retrieve`

Returns context packet only, without calling a model. Useful for debugging and evaluation.

### 8.4 `GET /memory/entities?scope=&query=`

Search entities in the graph by scope and text query.

### 8.5 `GET /memory/facts?scope=&query=`

Search facts in the graph.

### 8.6 `GET /health`

Returns gateway, graph, and transcript store health status.

---

## 9. Connector Strategy

Connectors are the integration bridges between AI tools and the gateway. Their complexity varies by tool type.

### 9.1 Connector Tiers

| Tier | Tool Type | Integration Method | Effort |
|---|---|---|---|
| Tier 1 (easiest) | Terminal CLI agents, custom scripts | Wrapper shell function or `OLLAMA_HOST` redirect | Low |
| Tier 2 | MCP-compatible assistants (Claude Desktop, Cursor) | MCP server / SSE endpoint | Medium |
| Tier 3 | IDE extensions (VS Code, Cursor) | Extension settings, custom endpoint URL | Medium |
| Tier 4 | Desktop apps without APIs | Transcript export → batch import | High |
| Tier 5 | Closed-source apps | Clipboard or share-sheet capture, manual import | Very high |

### 9.2 Recommended Connector Build Order

1. Terminal wrapper (immediate value, lowest effort)
2. Ollama proxy (`OLLAMA_HOST=localhost:8000` redirect)
3. Cursor / Claude Desktop via MCP
4. VS Code via custom model endpoint setting
5. Batch import from exported transcripts

### 9.3 MCP Integration

Graphiti ships with an MCP server that exposes `add_episode`, `search_nodes`, `search_facts`, and `get_episodes` as tool calls [cite:2]. MCP-compatible assistants can call these tools directly, making Graphiti the shared memory backend without requiring each tool to go through the gateway. However, the gateway is still recommended as the central router because it ensures consistent injection, logging, and extraction policy regardless of the tool.

---

## 10. Memory Quality Rules

Memory quality is as important as memory quantity. A polluted graph is worse than no graph.

### 10.1 Extraction Rules

- **Confidence scoring**: Assign confidence 0–1 to each extracted fact. Facts derived from repeated mentions score higher than single occurrences.
- **Deduplication**: Before writing a new fact or entity, check for semantic duplicates. Merge or supersede rather than creating duplicates.
- **Superseding**: When a newer statement contradicts an older fact, mark the old one as superseded with a reference to the new one. Never delete history.
- **Source provenance**: Every fact, entity, and episode must reference its source `event_id` in SQLite.
- **Decay**: Facts not confirmed in recent sessions can have confidence reduced over time.
- **Privacy scope**: Personal topics (health, finance, relationships) should only be included in explicitly marked personal namespaces, never leaked into work or project namespaces.

### 10.2 Retrieval Rules

- Always search the active project scope first.
- Then search the active app scope.
- Then search global work scope.
- Only search global personal scope if explicitly requested or if the query is clearly personal.
- Apply a memory budget: inject no more than 1,500 tokens of context per request.
- Prefer recent episodes over older facts when there is a conflict.
- Mark injected context as `[MEMORY]` so the user can inspect what was used.

---

## 11. Folder Structure

```
ai-memory-gateway/
├── apps/
│   ├── gateway/
│   │   ├── main.py               # FastAPI app entry point
│   │   ├── router.py             # /chat, /ingest, /retrieve, /health
│   │   ├── context_builder.py    # Assembles context packet
│   │   └── prompt_template.py    # Augmented prompt assembly
│   ├── ingestor/
│   │   ├── bulk_import.py        # Batch transcript import
│   │   └── parsers/              # Per-app transcript parsers
│   ├── retriever/
│   │   ├── graph_client.py       # Graphiti API wrapper
│   │   ├── transcript_search.py  # SQLite similarity search
│   │   └── scope_resolver.py     # Scope detection logic
│   └── workers/
│       ├── extraction_worker.py  # Async extraction from events
│       └── entity_extractor.py   # LLM-based entity/fact extraction
├── connectors/
│   ├── cli/
│   │   └── wrap_ollama.sh        # Shell wrapper for terminal use
│   ├── mcp/
│   │   └── mcp_server.py         # MCP endpoint for Claude/Cursor
│   └── imports/
│       └── chatgpt_export.py     # Example: parse ChatGPT export JSON
├── data/
│   ├── sqlite/
│   │   └── transcripts.db
│   ├── exports/                  # Imported transcript files
│   └── cache/                    # Embedding cache
├── schemas/
│   ├── events.py                 # Pydantic models for events
│   ├── graph.py                  # Graph node/relation models
│   └── prompts.py                # Prompt template models
├── config/
│   ├── apps.yaml                 # Registered apps and connector config
│   ├── scopes.yaml               # Scope rules and namespace mapping
│   └── models.yaml               # Available local model endpoints
├── scripts/
│   ├── start_gateway.sh
│   ├── start_neo4j.sh
│   └── run_extraction.sh
├── tests/
│   ├── test_retrieval.py
│   ├── test_extraction.py
│   └── test_gateway.py
├── docker/
│   ├── docker-compose.yml        # Neo4j + gateway
│   └── Dockerfile
├── requirements.txt
└── README.md
```

---

## 12. Build Roadmap

### Phase 1 — Proof of Concept

**Goal**: Validate the core loop: intercept one tool, retrieve memory, inject context, and store the result.

**Deliverables:**
- Neo4j running locally via Docker.
- Graphiti installed and connected to Neo4j.
- FastAPI gateway with `/chat`, `/ingest`, and `/retrieve`.
- SQLite transcript store operational.
- One terminal CLI wrapper redirecting prompts through the gateway.
- At least one project namespace populated with episodes from past imports.
- Manual test showing memory injection working.

**Success criteria**: Asking the same question twice in different sessions and confirming the second response is grounded in context from the first session.

### Phase 2 — Core Pipeline

**Goal**: Add real extraction, embeddings, and a second integration.

**Deliverables:**
- Async extraction worker running in background.
- Entity and fact extraction using local LLM.
- Embedding-based snippet retrieval from SQLite.
- Confidence scoring and deduplication.
- One MCP-based integration (Claude Desktop or Cursor).
- Scope detection using `cwd` and app metadata.

### Phase 3 — Multi-Tool and Polish

**Goal**: Reliable memory across the main tools in daily use.

**Deliverables:**
- Three or more connectors operational.
- Full memory quality rules enforced (confidence, deduplication, superseding).
- Admin dashboard for graph inspection.
- Batch importer for older transcript archives.
- Memory budget enforcement (context token limits).
- Privacy scope enforcement.

### Phase 4 — Advanced Retrieval

**Goal**: Smarter context selection and richer graph.

**Deliverables:**
- Multi-hop graph traversal in retrieval (e.g., fact → entity → related project).
- Temporal weighting: recent episodes weighted higher.
- Contradition detection during extraction.
- Per-project memory summaries for always-on context injection.
- Optional: lightweight visual graph browser.

---

## 13. Technology Choices

### 13.1 Recommended Stack

| Component | Choice | Rationale |
|---|---|---|
| Gateway | Python 3.11 + FastAPI | Fast async, easy to extend, good ecosystem |
| Graph memory engine | Graphiti (open source) | Built for AI agent memory, temporal awareness, MCP support [cite:2] |
| Graph database | Neo4j 5.26+ | Required by Graphiti, excellent for relationship traversal [cite:2] |
| Transcript store | SQLite | Zero-config, local, sufficient for millions of events |
| Embeddings | nomic-embed-text via Ollama, or mxbai-embed-large | Local, private, fast |
| Local model serving | Ollama | Simple API, broad model support, runs natively on macOS |
| Data validation | Pydantic v2 | Native to FastAPI, excellent schema enforcement |
| Background tasks | FastAPI BackgroundTasks + asyncio | Sufficient for v1; can upgrade to Celery/Redis later |
| Containerisation | Docker Compose | Isolates Neo4j without polluting the Mac environment |
| MCP integration | modelcontextprotocol Python SDK | Standard protocol for assistant tool integration [cite:4] |

### 13.2 Alternatives Considered

| Component | Alternative | Why Not Chosen |
|---|---|---|
| Graph memory | Basic Memory | More note-centric than graph-native; less suited for dynamic agent memory [cite:20] |
| Graph memory | mcp-knowledge-graph | Good for simple entity/relation memory, but lacks temporal and episode support [cite:21] |
| Graph DB | FalkorDB | Graphiti supports it but Neo4j has better documentation and tooling for early development |
| Graph DB | Kuzu | Embedded, low-overhead, but fewer features for agent-scale graphs |
| Graph RAG | Microsoft GraphRAG | Better for static document corpora than dynamic conversation memory [cite:6] |

---

## 14. Privacy and Security

- All data remains on-device. Nothing is sent to external services unless the user explicitly chooses a cloud model endpoint.
- Sensitive scope categories (personal, health, finance) require explicit namespace assignment and are never crossed into work or project scopes by default.
- The gateway runs exclusively on `localhost`. No inbound network access from outside the Mac.
- Fact extraction uses a local model to avoid sending conversation content to external APIs.
- Transcript export and backup are opt-in operations.

---

## 15. Open Questions / Future Considerations

- **Cross-device sync**: A future version could sync the graph to a private home server or encrypted cloud store.
- **Memory visualisation**: A graph browser would make the memory contents inspectable and editable.
- **Memory sharing**: Sharing selected namespaces with collaborators or team members.
- **Fine-tuning**: Using the accumulated graph as training data to fine-tune a personal local model.
- **Voice capture**: Adding voice AI interactions (e.g., dictated notes) as episode sources.
- **Contradiction resolution UI**: Letting the user manually adjudicate conflicting facts in the graph.

---

## Appendix A: Key Open-Source References

| Project | URL | Role in this system |
|---|---|---|
| Graphiti | https://github.com/getzep/graphiti | Graph memory engine and MCP server [cite:2] |
| Microsoft GraphRAG | https://github.com/microsoft/graphrag | Reference for graph extraction patterns [cite:6] |
| Basic Memory | https://github.com/basicmachines-co/basic-memory | Reference for local-first MCP memory [cite:1] |
| mcp-knowledge-graph | https://github.com/shaneholloman/mcp-knowledge-graph | Reference for entity/relation memory schema [cite:4] |
| MCP Memory Server | https://github.com/modelcontextprotocol/servers/tree/main/src/memory | Reference MCP memory implementation [cite:29] |

