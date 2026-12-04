# AGENTS.md — aimkgg

Local-first AI memory gateway: FastAPI on `localhost:9000`, Neo4j 5.26 in Docker, Graphiti, `mistral:7b` and `nomic-embed-text` through Ollama. Shared rules: `~/Developer/ai_ops/GROUND_RULES.md`.

## Layout
- `apps/gateway/` the API (`router.py` holds retrieval and ingest)
- `connectors/` MCP server and Ollama wrapper
- `scripts/` watchers, importers, graph cleanup
- `tests/` tests

## Rules
- Every AI tool on this Mac uses the running gateway. Do not stop or restart it unless the user asks (`launchctl kickstart -k gui/$(id -u)/com.aimkgg.gateway`).
- `scripts/execute_graph_cleanup.py` and `scripts/purge_sqlite_noise_rows.py` delete data: dry run only, unless the user asks.
- Never read, print or commit `.env`.
- `group_id` cannot contain colons (`_sanitize_group_id()`).
- `scripts/watch_local_dbs.py` logs to stdout only. Do not add a file handler.
- A new script or service goes into the table in `CLAUDE.md`.
- Memory scope: `project:aimkgg`.
