# AI Memory Knowledge Graph Gateway

> **Every AI conversation on your Mac, remembered forever — and injected automatically into every future one.**

![aimkgg overview — the AI amnesia problem and the local gateway solution](docs/aimkgg_overview.png)

A local-first, privacy-preserving memory layer that sits between you and all the AI tools you use. It captures every conversation, extracts structured knowledge into a Neo4j graph, and injects the right context into every new prompt — so no model ever starts from scratch again.

All data stays on your machine. No cloud. No subscriptions. No data leaving your Mac.

---

## The Problem This Solves

You use multiple AI tools every day — Claude Desktop, Ollama in the terminal, Cursor, coding agents, chat interfaces. Each one is stateless. Each one starts cold. You re-explain the same preferences, re-describe the same project architecture, re-establish the same context, over and over.

**Monday:** You tell Claude you're using FastAPI with a Neo4j backend and you prefer async patterns.  
**Wednesday:** You open Ollama in a new terminal and ask a related question — it knows nothing.  
**Friday:** You ask Cursor about your architecture — it knows nothing.  
**Next week:** You're back in Claude, explaining everything from scratch again.

This is the problem. Every AI tool you use is an amnesiac that forgets everything the moment the session ends.

---

## What It Looks Like After

**Monday:** You tell Claude you're using FastAPI with Neo4j. The gateway captures and graphs this.

**Wednesday:** You open Ollama CLI and ask: *"What's the right way to structure my async worker?"* — Without you saying anything else, the gateway injects your stack, your project context, and the architectural decisions you made on Monday into the prompt. Ollama answers in terms of your actual codebase, not a generic tutorial.

**Friday:** Cursor asks you to elaborate on something. The MCP connector pulls the same graph — it already knows your repo structure, your tech choices, your team conventions.

**Next week:** You open a new Claude conversation: *"Where did we land on the database schema?"* — Claude silently retrieves the relevant facts, decisions, and the reasoning behind them. It answers as if it was there.

The graph grows with every conversation. The more you use it, the smarter every tool gets.

---

## How It Works

```
┌─────────────────────────────────────────────────────────────────────┐
│             Your Mac — AI Tools You Already Use                     │
│  Claude Desktop · Ollama CLI · Cursor · Hermes · Opencode           │
│  Google Antigravity · Gemini CLI · ChatGPT (export) · Perplexity    │
└─────────────────────────────┬───────────────────────────────────────┘
                              │  every prompt routes here
                              ▼
┌─────────────────────────────────────────────────────────────────────┐
│                  Gateway  (localhost:9000)                           │
│                                                                     │
│  1. Detect scope (which project / app is this from?)                │
│  2. Query knowledge graph for relevant context                      │
│  3. Assemble augmented prompt  [MEMORY CONTEXT] + your prompt       │
│  4. Forward to your target model (Ollama / Anthropic / OpenAI)      │
│  5. Store the full turn to SQLite                                   │
│  6. Queue async extraction → entities, facts, decisions → Neo4j     │
└────────────────┬─────────────────────────┬──────────────────────────┘
                 │                         │
                 ▼                         ▼
    ┌────────────────────┐    ┌──────────────────────────┐
    │  Knowledge Graph   │    │  Transcript Store        │
    │  Graphiti + Neo4j  │    │  SQLite — raw events,    │
    │  facts · nodes ·   │    │  sessions, full text,    │
    │  episodes · prefs  │    │  provenance              │
    └────────────────────┘    └──────────────────────────┘
```

### Memory is structured, not just stored

Every conversation is processed by a local LLM (Mistral 7B via Ollama) that extracts:

- **Facts** — verifiable claims ("port 9000 is used for the gateway")
- **Decisions** — architectural or design choices with rationale
- **Preferences** — how you like things done, tools you prefer, patterns you avoid
- **Entities** — projects, repositories, people, tools, concepts and how they relate
- **Episodes** — summaries of what happened in each session

These live in Neo4j as a temporally-aware graph via [Graphiti](https://github.com/getzep/graphiti). Newer facts supersede older ones. Confidence scores decay for things not reinforced. Contradictions are tracked, not silently overwritten.

---

## Memory Scopes

Memory is namespaced so context never leaks across boundaries:

| Scope | What it holds |
|---|---|
| `project:<repo-name>` | Architecture decisions, file structure, tasks, bugs — for one codebase |
| `global:work` | Cross-project work habits, team context, recurring decisions |
| `app:<tool-name>` | Tool-specific settings and usage patterns |
| `global:personal` | Personal preferences, goals — never crossed into work scopes |

When you ask a question from inside a git repo, the gateway automatically detects the project and searches the right scopes in priority order.

---

## Supported AI Tools

### Real-time (auto-captured)

| Tool | Connector | How |
|---|---|---|
| **Ollama CLI** | Shell wrapper | `source connectors/cli/wrap_ollama.sh` — intercepts every `ollama run` call |
| **Claude Desktop** | MCP server | 4 tools registered: `memory_retrieve`, `memory_ingest`, `memory_search_facts`, `memory_search_nodes` |
| **Cowork (Claude)** | MCP + db-watcher | Session DB polled every 30s by the real-time watcher daemon |
| **Hermes** | db-watcher | SQLite DB polled every 30s; user/assistant turns paired and ingested |
| **Opencode** | db-watcher | Same watcher, role column handling for Opencode's schema |

### Import (historical backfill)

| Tool | Importer |
|---|---|
| **ChatGPT** | `scripts/import_chatgpt_export.py` — parses OpenAI's export JSON |
| **Google Antigravity** | `scripts/import_antigravity_sessions.py` |
| **Gemini CLI** | `scripts/import_gemini_cli_sessions.py` |
| **Perplexity** | `scripts/perplexity_export.py` |
| **Generic transcripts** | `scripts/import_transcripts.py` |

---

## Prerequisites

- **macOS** with [Docker Desktop](https://www.docker.com/products/docker-desktop/) running
- **[Ollama](https://ollama.com)** installed and running (`ollama serve`)
- **Python 3.11+** (or use `uv`)
- **`jq`** for the CLI wrapper (`brew install jq`)

---

## Setup (~15 minutes)

### 1. Clone and install dependencies

```bash
git clone https://github.com/ramkyc/aimkgg.git
cd aimkgg
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Or with `uv`:
```bash
uv sync
```

### 2. Configure environment

```bash
cp .env.example .env
```

Open `.env` and verify:
```
OLLAMA_REAL_HOST=http://localhost:11434
NEO4J_PASSWORD=aimkgg_local_secret
OPENAI_API_KEY=ollama          # Required by Graphiti SDK — leave as "ollama" for local use
```

### 3. Pull the required Ollama models

The gateway uses three distinct model roles when running locally via Ollama:

| Role | Default model | Env var to override | Used by |
|---|---|---|---|
| **Extraction** | `mistral:7b` | `EXTRACTION_MODEL` | Graphiti entity/fact extraction from ingested turns |
| **Summarization** | `mistral:7b` | `SUMMARIZE_MODEL` | Compact turn summaries written at ingest time for snippet retrieval |
| **Embeddings** | `nomic-embed-text` | `EMBEDDING_MODEL` | Semantic similarity search over the transcript store |

Extraction and summarization share the same default model and can be configured independently. A 7B instruct model works well for both; larger models will produce higher-quality graph extractions at the cost of speed.

```bash
ollama pull mistral             # Extraction + summarization (default for both roles)
ollama pull nomic-embed-text    # Embeddings
```

If you want to use a different model for either role, set the relevant env var in `.env` before starting the gateway:

```bash
EXTRACTION_MODEL=qwen2.5:7b
SUMMARIZE_MODEL=qwen2.5:7b
EMBEDDING_MODEL=nomic-embed-text
```

> **Chat models** (what you actually talk to via `ollama run` or the `/chat` endpoint) are separate — pull whichever you use: `llama3.2:latest`, `qwen2.5:7b`, `deepseek-r1:14b`, etc. See `config/models.yaml` for the full list of configured endpoints including OpenAI and Anthropic cloud options.

### 4. Start Neo4j

```bash
./scripts/start_neo4j.sh
```

This starts a Neo4j 5.26 container via Docker Compose. Wait ~10 seconds for it to be ready.

### 5. Start the gateway

```bash
source .venv/bin/activate
./scripts/start_gateway.sh
```

Verify it's running:
```bash
curl http://localhost:9000/health
```

You should see `{"status": "ok", ...}`.

---

## Connect Your AI Tools

### Ollama CLI (immediate, no restart needed)

Add to your `~/.zshrc` (or `~/.bashrc`):

```bash
source /path/to/aimkgg/connectors/cli/wrap_ollama.sh
```

Then reload: `source ~/.zshrc`

Every subsequent `ollama run mistral "your prompt"` now routes through the gateway — your prompt is pre-loaded with relevant memory, and the response is stored and graphed.

### Claude Desktop (MCP)

Run the setup script:
```bash
./scripts/setup_mcp.sh
```

Or add manually to `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "ai-memory-gateway": {
      "command": "/path/to/aimkgg/.venv/bin/python",
      "args": ["/path/to/aimkgg/connectors/mcp/mcp_server.py"],
      "env": {
        "GATEWAY_URL": "http://localhost:9000",
        "MCP_APP_ID": "claude-desktop"
      }
    }
  }
}
```

Restart Claude Desktop. Four memory tools will appear. Then add the system prompt from `connectors/mcp/SYSTEM_PROMPT.md` to your Claude Desktop project — this tells Claude to use the tools automatically, silently, on every conversation.

### Real-time Watcher (for Hermes, Opencode, Cowork)

The watcher daemon polls local SQLite session databases every 30 seconds and ingests new turns automatically:

```bash
python scripts/watch_local_dbs.py
```

To run it as a persistent background agent that survives reboots:
```bash
./scripts/install_launchd.sh
```

---

## Import Your History

Don't start with an empty graph. Import everything you already have.

### ChatGPT export
1. Go to ChatGPT → Settings → Data Controls → Export Data
2. Download and unzip the archive
3. Run: `python scripts/import_chatgpt_export.py --file /path/to/conversations.json --scope global:work`

### Gemini CLI
```bash
python scripts/import_gemini_cli_sessions.py --scope global:work
```

### Generic conversation files
```bash
python scripts/import_transcripts.py --dir /path/to/transcripts/ --scope project:my-project
```

The more history you import, the immediately richer your graph becomes. Importing even 3–6 months of ChatGPT history will give Claude and Ollama remarkable context about your preferences and past decisions from day one.

---

## Getting the Most Out of It

### Assign scopes intentionally

When starting work on a project, use the project scope consistently. From inside a git repo, scope is auto-detected from the directory name. You can also set it explicitly in prompts or connector configs. A well-scoped graph means project-specific questions get project-specific answers, not noise from unrelated conversations.

### Use a Claude Desktop Project with the system prompt

The `connectors/mcp/SYSTEM_PROMPT.md` file contains a system prompt for your Claude Desktop project. Add it. With it, Claude will silently call `memory_retrieve` before every single response — you never have to ask it to use memory. It just does.

### Ask about your own memory

The graph is queryable:

```bash
# What facts does the system know about a topic?
curl "http://localhost:9000/memory/facts?query=database+schema&scope=project:aimkgg"

# What entities are in the graph?
curl "http://localhost:9000/memory/entities?query=FastAPI&scope=global:work"
```

Or from Claude Desktop (with MCP connected), just ask:  
*"What do you know about my preferences for error handling?"* — Claude will call `memory_search_facts` and tell you exactly what's in the graph.

### Let it run for a week, then notice the difference

The graph compounds. In week one you'll notice it knows your stack. By week three it knows your idioms, your past bugs, the decisions you reversed and why, the tools you switched away from. By month two, every AI conversation you have on your Mac is grounded in months of accumulated context. The cold-start problem is gone.

### Import before you start

If you have existing ChatGPT or Claude history, import it before doing anything else. The backfill importers can ingest months of history in minutes, and the extraction worker will process it in the background. Starting with a full graph is dramatically better than starting empty.

---

## API Reference

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/chat` | Memory-augmented model request |
| `POST` | `/ingest` | Bulk import past transcripts |
| `POST` | `/retrieve` | Retrieve context only (no model call — for debugging) |
| `GET` | `/memory/facts` | Search facts: `?query=...&scope=...` |
| `GET` | `/memory/entities` | Search entities: `?query=...&scope=...` |
| `GET` | `/health` | Gateway, graph, and store health check |

### Example: direct `/chat` call

```bash
curl -X POST http://localhost:9000/chat \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "What database schema did we settle on for the events table?",
    "app_id": "terminal",
    "scope": "project:aimkgg",
    "target_model": "mistral"
  }'
```

The response includes the model's answer plus a `memory_context_used` block showing how many facts, nodes, and episodes were injected.

---

## Running Tests

```bash
source .venv/bin/activate
pytest tests/ -v
```

---

## Architecture Decisions

**Why Neo4j + Graphiti?** Graphiti is purpose-built for temporally-aware AI agent memory. It handles episode ingestion, hybrid semantic+graph search, contradiction tracking, and confidence decay out of the box. Neo4j gives you a full Cypher query interface for anything beyond what the API exposes.

**Why local models for extraction?** Entity and fact extraction involves sending your raw conversations to a model. Using Ollama locally means none of your data touches an external API during the extraction step.

**Why SQLite for transcripts?** Raw events need guaranteed durability before the async extraction queue runs. SQLite is zero-config, fast for writes, and sufficient for millions of events. It also serves as the full provenance store — every fact in Neo4j can be traced back to its source event.

**Why a gateway instead of per-tool plugins?** A central gateway enforces consistent injection policy, logging, and extraction across every tool. Per-tool plugins fragment the graph and let each tool implement memory differently. The gateway means adding a new tool is a thin connector, not a memory reimplementation.

---

## Privacy

- All conversation data is stored locally on your Mac — SQLite and Neo4j, both under the project directory.
- Fact extraction uses a local Ollama model — your conversations are never sent to an external API for processing.
- The gateway binds exclusively to `localhost:9000`. It is not accessible from the network.
- Personal scope (`global:personal`) is isolated by design — it never leaks into work or project scopes.
- If you use a cloud model endpoint (e.g., Anthropic or OpenAI) for chat responses, your prompts will be sent there — but the extraction step that builds the graph remains local.

---

## Related Projects

- [Graphiti](https://github.com/getzep/graphiti) — the graph memory engine powering this system
- [Basic Memory](https://github.com/basicmachines-co/basic-memory) — a simpler, note-centric local memory alternative
- [MCP Knowledge Graph](https://github.com/shaneholloman/mcp-knowledge-graph) — entity/relation memory for MCP tools

---

## License

MIT
