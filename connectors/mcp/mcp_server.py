"""
mcp_server.py
─────────────
MCP (Model Context Protocol) server that exposes the AI Memory Gateway's
memory operations as callable tools for Claude Desktop.

Tools exposed:
  memory_retrieve       Pull relevant memory context for the current conversation
  memory_ingest         Store a completed conversation turn in the graph
  memory_search_facts   Search facts in the knowledge graph
  memory_search_nodes   Search entities in the knowledge graph

Setup — run scripts/setup_mcp.sh, then restart Claude Desktop.
Or add manually to ~/Library/Application Support/Claude/claude_desktop_config.json:

  {
    "mcpServers": {
      "ai-memory-gateway": {
        "command": "/Users/ramakrishna/Developer/aimkgg/.venv/bin/python",
        "args": ["/Users/ramakrishna/Developer/aimkgg/connectors/mcp/mcp_server.py"],
        "env": { "GATEWAY_URL": "http://localhost:9000" }
      }
    }
  }
"""

from __future__ import annotations

import json
import logging
import os
import sys

import anyio
import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

# ── Config ─────────────────────────────────────────────────────────────────────

GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:9000")
APP_ID = os.environ.get("MCP_APP_ID", "claude-desktop")

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
logger = logging.getLogger(__name__)

app = Server("ai-memory-gateway")


# ── Tool definitions ───────────────────────────────────────────────────────────

@app.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="memory_retrieve",
            description=(
                "Retrieve relevant memory context from the knowledge graph for the "
                "current conversation topic. Call this at the START of a conversation "
                "when the user asks about something they may have discussed before, or "
                "when you want to check what is already known about a topic or person. "
                "Returns a structured memory block with known facts, past episodes, and "
                "related entities."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "The user's current message or topic to retrieve memory for",
                    },
                    "scope": {
                        "type": "string",
                        "description": "Memory scope. Use 'global:work' for general work conversations, 'project:NAME' for project-specific context.",
                        "default": "global:work",
                    },
                },
                "required": ["prompt"],
            },
        ),
        Tool(
            name="memory_ingest",
            description=(
                "Save a completed conversation turn to the memory graph. Call this at "
                "the END of a conversation, or after any exchange containing a decision, "
                "preference, fact, or piece of knowledge worth remembering. The turn will "
                "be processed by the extraction worker to build entities and facts."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "The user's message",
                    },
                    "response": {
                        "type": "string",
                        "description": "Your (the assistant's) response",
                    },
                    "scope": {
                        "type": "string",
                        "description": "Memory scope, e.g. 'global:work' or 'project:aimkgg'",
                        "default": "global:work",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Optional session identifier to group related turns",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional tags, e.g. ['decision', 'architecture']",
                    },
                },
                "required": ["prompt", "response"],
            },
        ),
        Tool(
            name="memory_search_facts",
            description=(
                "Search for specific facts or claims in the knowledge graph. "
                "Use when the user asks about something specific (e.g., 'what did I "
                "decide about X', 'do you know my preference for Y')."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural language search query"},
                    "scope": {"type": "string", "default": "global:work"},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="memory_search_nodes",
            description=(
                "Search for entities (people, projects, tools, concepts) in the "
                "knowledge graph. Use when the user references something by name "
                "and you want to find everything known about it."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Entity name or description to search for"},
                    "scope": {"type": "string", "default": "global:work"},
                },
                "required": ["query"],
            },
        ),
    ]


# ── Tool call handlers ─────────────────────────────────────────────────────────

@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            if name == "memory_retrieve":
                resp = await client.post(
                    f"{GATEWAY_URL}/retrieve",
                    json={
                        "prompt": arguments["prompt"],
                        "scope": arguments.get("scope", "global:work"),
                        "app_id": APP_ID,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                context = data.get("context_block", "")
                stats = data.get("memory_context_used", {})
                total = sum(stats.get(k, 0) for k in ("facts", "nodes", "episodes", "snippets"))
                if total == 0:
                    return [TextContent(type="text", text="(No relevant memory found for this topic)")]
                return [TextContent(type="text", text=context)]

            elif name == "memory_ingest":
                resp = await client.post(
                    f"{GATEWAY_URL}/ingest",
                    json={
                        "source_app": APP_ID,
                        "scope": arguments.get("scope", "global:work"),
                        "events": [{
                            "prompt": arguments["prompt"],
                            "response": arguments["response"],
                            "session_id": arguments.get("session_id", ""),
                            "tags": arguments.get("tags", ["claude-desktop"]),
                        }],
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                accepted = data.get("accepted", 0)
                return [TextContent(
                    type="text",
                    text=f"Saved {accepted} turn(s) to memory. The extraction worker will process them within ~30 seconds.",
                )]

            elif name == "memory_search_facts":
                resp = await client.get(
                    f"{GATEWAY_URL}/memory/facts",
                    params={
                        "query": arguments["query"],
                        "scope": arguments.get("scope", "global:work"),
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                results = data.get("results", [])
                if not results:
                    return [TextContent(type="text", text="No facts found matching that query.")]
                lines = [f"- {r.get('claim', r)}" for r in results]
                return [TextContent(type="text", text="\n".join(lines))]

            elif name == "memory_search_nodes":
                resp = await client.get(
                    f"{GATEWAY_URL}/memory/entities",
                    params={
                        "query": arguments["query"],
                        "scope": arguments.get("scope", "global:work"),
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                results = data.get("results", [])
                if not results:
                    return [TextContent(type="text", text="No entities found matching that query.")]
                lines = [
                    f"- {r.get('name', '?')}" + (f": {r['summary']}" if r.get("summary") else "")
                    for r in results
                ]
                return [TextContent(type="text", text="\n".join(lines))]

            else:
                return [TextContent(type="text", text=f"Unknown tool: {name}")]

        except httpx.ConnectError:
            return [TextContent(
                type="text",
                text=f"Cannot reach the AI Memory Gateway at {GATEWAY_URL}. "
                     "Make sure it is running: ./scripts/start_gateway.sh",
            )]
        except httpx.HTTPStatusError as exc:
            return [TextContent(
                type="text",
                text=f"Gateway returned {exc.response.status_code}: {exc.response.text[:200]}",
            )]
        except Exception as exc:
            logger.exception("Unexpected error in tool %s", name)
            return [TextContent(type="text", text=f"Error: {type(exc).__name__}: {exc}")]


# ── Entrypoint ─────────────────────────────────────────────────────────────────

async def _main() -> None:
    logger.info("Starting AI Memory Gateway MCP server (gateway: %s)", GATEWAY_URL)
    async with stdio_server() as (read_stream, write_stream):
        await app.run(
            read_stream,
            write_stream,
            app.create_initialization_options(),
        )

if __name__ == "__main__":
    anyio.run(_main)
