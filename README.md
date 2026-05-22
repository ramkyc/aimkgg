# AI Memory Knowledge Graph Gateway

A local-first memory layer for macOS. Every AI conversation on your Mac is captured, structured into a knowledge graph, and injected as context into every future request — so no model ever starts from scratch again.

---

## Architecture

```
Mac AI Tools (Cursor, Claude Desktop, Ollama CLI, scripts…)
          │
          ▼
  Gateway  localhost:8000
  ├── Retrieves relevant memory from the graph
  ├── Injects context into the prompt
  ├── Forwards to target model (Ollama / OpenAI / Anthropic)
  ├── Stores the full turn to SQLite
  └── Queues async extraction → Graphiti → Neo4j
```

---

## Prerequisites

- macOS with Docker Desktop running
- Ollama with at least one model pulled (ollama pull llama3.2)
- Python 3.11+
- jq for the CLI wrapper (brew install jq)

---

## Setup (Phase 1 — ~10 minutes)

### 1. Install dependencies

```bash
cd /Users/ramakrishna/Developer/aimkgg
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure environment

```bash
cp .env.example .env
# Verify: OLLAMA_REAL_HOST=http://localhost:11434
# Verify: NEO4J_PASSWORD=aimkgg_local_secret  (must match docker-compose.yml)
```

### 3. Start Neo4j

```bash
./scripts/start_neo4j.sh
```

### 4. Pull the embedding model

```bash
ollama pull nomic-embed-text
```

### 5. Start the gateway

```bash
source .venv/bin/activate
./scripts/start_gateway.sh
```

Verify: curl http://localhost:8000/health

### 6. Activate the Ollama CLI wrapper

Add to ~/.zshrc:

```bash
source /Users/ramakrishna/Developer/aimkgg/connectors/cli/wrap_ollama.sh
```

Then: source ~/.zshrc

---

## Connect Claude Desktop (MCP)

Add to ~/Library/Application Support/Claude/claude_desktop_config.json:

```json
{
  "mcpServers": {
    "ai-memory-gateway": {
      "command": "/Users/ramakrishna/Developer/aimkgg/.venv/bin/python",
      "args": ["/Users/ramakrishna/Developer/aimkgg/connectors/mcp/mcp_server.py"],
      "env": {
        "GATEWAY_URL": "http://localhost:8000",
        "MCP_APP_ID": "claude-desktop"
      }
    }
  }
}
```

Restart Claude Desktop. Five new tools appear: memory_chat, memory_retrieve, memory_search_facts, memory_search_nodes, memory_ingest.

---

## API Quick Reference

POST /chat       — Memory-augmented model request
POST /ingest     — Bulk import past transcripts
POST /retrieve   — Context retrieval only (debug)
GET  /memory/facts    — Search facts: ?query=...&scope=...
GET  /memory/entities — Search entities: ?query=...&scope=...
GET  /health          — System health check

---

## Memory Scopes

project:<repo-name>  — Per-project memory (auto-detected from cwd)
app:<tool-name>      — Tool-specific context
global:work          — Cross-project work memory
global:personal      — Personal context (explicit only, never crossed)

---

## Running Tests

```bash
source .venv/bin/activate
pytest tests/ -v
```
