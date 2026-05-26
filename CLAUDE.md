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

## All scripts and services — ALWAYS check here before saying "I don't recognise this"

| Script / process | What it does | launchd label |
|---|---|---|
| `apps/gateway/main.py` | FastAPI gateway, port 9000 | `com.aimkgg.gateway` |
| `connectors/mcp/mcp_server.py` | MCP server for Claude Desktop | (spawned by Claude.app per session) |
| `connectors/cli/wrap_ollama.sh` | Shell wrapper that intercepts `ollama run` | (sourced manually) |
| `scripts/watch_local_dbs.py` | **Critical daemon** — polls Hermes/Opencode/Codex SQLite DBs every 30s, POSTs new turns to /ingest | `com.aimkgg.db-watcher` |
| `scripts/import_cowork_sessions.py` | Nightly bulk importer of Cowork JSONL sessions | `com.aimkgg.cowork-import` |
| `scripts/import_transcripts.py` | One-shot CLI bulk importer (Claude export, plain text, requeue) | (manual) |
| `scripts/start_neo4j.sh` | Starts Neo4j Docker container | `com.aimkgg.neo4j` |
| `scripts/start_gateway.sh` | Starts uvicorn (manual fallback) | — |
| `scripts/install_launchd.sh` | Registers all launchd agents | — |
| `scripts/aimkgg.sh` | **Unified management CLI** — `start\|stop\|restart\|status\|logs` for all services | — |

**Rule: when you see an unfamiliar process name in `ps aux` or anywhere else, check `scripts/` and `connectors/` FIRST before asserting it is unknown or unrelated to this project.**

## Documentation rule — ENFORCE on every change

**Whenever a new script, service, or significant feature is added to this project:**
1. Add it to the table above in `CLAUDE.md`
2. Update `project_aimkgg_status.md` in the memory directory with what was built, why, and any gotchas
3. If it is a new launchd service, add its label to the "All launchd services" list in the memory file

This is how we prevent "wild goose chases" caused by undocumented processes.

## launchd — correct restart syntax

```bash
# CORRECT — use the service label:
launchctl stop com.aimkgg.gateway && launchctl start com.aimkgg.gateway

# WRONG — passing the plist file path silently does nothing:
launchctl stop ~/Library/LaunchAgents/com.aimkgg.gateway.plist   # ← DON'T DO THIS

# Force kill + restart (most reliable):
launchctl kickstart -k gui/$(id -u)/com.aimkgg.gateway
```

## Key gotchas (read before changing anything)

- `OPENAI_API_KEY=ollama` must be in `.env` — Graphiti's SDK validates a key exists
- `group_id` cannot contain colons — `_sanitize_group_id()` handles this
- `add_episode()` requires `reference_time=datetime.now(timezone.utc)`
- `retrieve_episodes()` is the correct method name (not `get_episodes`)
- MCP stdio_server is an async context manager, not a coroutine
- Claude Desktop system prompt must explicitly ban use of built-in memory files
- `watch_local_dbs.py` logging: stdout only — NO FileHandler. launchd redirects stdout→`logs/watcher.log`. Adding a FileHandler causes every line to appear twice.
- `launchctl stop/start` requires the SERVICE LABEL, not the plist path. Using the path silently fails and the old process keeps running (check PIDs to confirm a restart actually worked).
- Multiple `mcp_server.py` processes are normal — Claude.app spawns one per session. They're all harmless, all connect to the same gateway.
