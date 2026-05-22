#!/usr/bin/env python3
"""
debug_add_episode.py — run this from the aimkgg project root to expose
the exact TypeError that Graphiti raises during add_episode.

Usage:
    cd /Users/ramakrishna/Developer/aimkgg
    source .env
    python scripts/debug_add_episode.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

# ── Load .env manually so you can run this without the gateway ─────────────
_ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
if os.path.exists(_ENV_PATH):
    with open(_ENV_PATH) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())

# ── Config ─────────────────────────────────────────────────────────────────
NEO4J_URI      = os.environ.get("NEO4J_URI",       "bolt://localhost:7687")
NEO4J_USER     = os.environ.get("NEO4J_USER",      "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD",  "aimkgg_local_secret")
OLLAMA_BASE    = os.environ.get("OLLAMA_REAL_HOST", "http://localhost:11434")
OLLAMA_V1      = OLLAMA_BASE.rstrip("/") + "/v1"
LLM_MODEL      = os.environ.get("EXTRACTION_MODEL", "mistral:7b")
EMBED_MODEL    = os.environ.get("EMBEDDING_MODEL",  "nomic-embed-text")

print(f"NEO4J_URI:    {NEO4J_URI}")
print(f"OLLAMA_V1:    {OLLAMA_V1}")
print(f"LLM_MODEL:    {LLM_MODEL}")
print(f"EMBED_MODEL:  {EMBED_MODEL}")
print()

# ── Import Graphiti ────────────────────────────────────────────────────────
try:
    from graphiti_core import Graphiti
    from graphiti_core.nodes import EpisodeType
    from graphiti_core.llm_client import LLMConfig
    from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient
    from graphiti_core.embedder import OpenAIEmbedder, OpenAIEmbedderConfig
    print("✓ graphiti_core imported OK")
except ImportError as e:
    print(f"✗ graphiti_core import failed: {e}")
    sys.exit(1)

# ── Patch OpenAIGenericClient to log every raw API call ───────────────────
_original_generate = None
try:
    _original_generate = OpenAIGenericClient.generate
    async def _patched_generate(self, messages, response_model=None, **kwargs):
        print("\n[DEBUG] LLM generate called")
        print(f"  response_model={response_model}")
        print(f"  kwargs={list(kwargs.keys())}")
        print(f"  messages (first 200 chars): {str(messages)[:200]}")
        try:
            result = await _original_generate(self, messages, response_model=response_model, **kwargs)
            print(f"  → success, result type: {type(result)}")
            return result
        except Exception as exc:
            print(f"\n[DEBUG] LLM generate EXCEPTION: {type(exc).__name__}: {exc}")
            traceback.print_exc()
            raise
    OpenAIGenericClient.generate = _patched_generate
    print("✓ OpenAIGenericClient.generate patched for debug logging")
except AttributeError:
    print("  (could not patch LLM client — method name may differ)")

async def main():
    llm_client = OpenAIGenericClient(
        config=LLMConfig(api_key="ollama", model=LLM_MODEL, base_url=OLLAMA_V1)
    )
    embedder = OpenAIEmbedder(
        config=OpenAIEmbedderConfig(api_key="ollama", embedding_model=EMBED_MODEL, base_url=OLLAMA_V1)
    )

    print("\nConnecting to Neo4j...")
    g = Graphiti(
        uri=NEO4J_URI,
        user=NEO4J_USER,
        password=NEO4J_PASSWORD,
        llm_client=llm_client,
        embedder=embedder,
    )
    try:
        await g.build_indices_and_constraints()
        print("✓ Neo4j connected")
    except Exception as exc:
        print(f"✗ Neo4j connection failed: {exc}")
        traceback.print_exc()
        return

    print("\nCalling add_episode (this is where the TypeError typically appears)...")
    try:
        from datetime import datetime, timezone
        result = await g.add_episode(
            name="debug-test-episode",
            episode_body="The user prefers Python for scripting. They are building a knowledge graph gateway.",
            group_id="debug-test",
            source=EpisodeType.message,
            source_description="debug test",
            reference_time=datetime.now(timezone.utc),
        )
        print(f"\n✓ add_episode succeeded! UUID: {result.uuid if result else 'None'}")
    except TypeError as exc:
        print(f"\n✗ TypeError (the one we're debugging):")
        traceback.print_exc()
    except Exception as exc:
        print(f"\n✗ {type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        await g.close()

if __name__ == "__main__":
    asyncio.run(main())
