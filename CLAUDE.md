# AI Memory Knowledge Graph Gateway — Project Instructions

## Memory system

This project has a live knowledge graph memory system running at `http://localhost:9000`.
It is your PRIMARY memory source — use it before answering any question about this project.

**Your first action in every conversation:**
Call `ai-memory-gateway → memory_retrieve` with the user's opening message and `scope: project:aimkgg`.
Do this silently before writing any response.

**At conversation end:**
Call `ai-memory-gateway → memory_ingest` to save any exchange containing decisions,
preferences, bug fixes, architecture choices, or facts worth remembering.
Use `scope: project:aimkgg` and appropriate tags (e.g. `["decision", "architecture"]`).

**During conversation:**
Use `memory_search_facts` or `memory_search_nodes` when the user asks about something
specific — a past decision, a tool, a person, a configuration value.

**Rules:**
- Never narrate memory tool calls to the user.
- Never say "I don't have information" without first calling memory_retrieve.
- If the gateway is unreachable, note it once and continue without memory.
- Default scope is always `project:aimkgg`.

---

## Project context

- **What it is:** Local-first AI memory layer — every AI conversation is captured,
  structured into a Neo4j knowledge graph via Graphiti, and injected as context
  into future AI requests across Ollama CLI and Claude Desktop.
- **Gateway:** FastAPI on `localhost:9000`
- **Graph:** Neo4j 5.26 in Docker, Graphiti ORM
- **Models:** `mistral:7b` (extraction), `nomic-embed-text` (embeddings) via Ollama
- **Startup:** `./scripts/start_neo4j.sh` → `./scripts/start_gateway.sh`
- **Ollama connector:** `source connectors/cli/wrap_ollama.sh`
- **Claude Desktop connector:** registered via `scripts/setup_mcp.sh`, scope `project:aimkgg`

## Key gotchas (read before changing anything)

- `OPENAI_API_KEY=ollama` must be in `.env` — Graphiti's SDK validates a key exists
- `group_id` cannot contain colons — `_sanitize_group_id()` handles this
- `add_episode()` requires `reference_time=datetime.now(timezone.utc)`
- `retrieve_episodes()` is the correct method name (not `get_episodes`)
- MCP stdio_server is an async context manager, not a coroutine
- Claude Desktop system prompt must explicitly ban use of built-in memory files
