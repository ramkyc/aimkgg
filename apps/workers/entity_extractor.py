"""
entity_extractor.py
───────────────────
Uses a local Ollama model to extract structured entities and facts from a
raw conversation turn. Returns an ExtractionResult that the extraction worker
then writes to Graphiti.

The extraction prompt is deliberately compact so it works well with small models
(mistral:7b, llama3.2:3b). For best results, use a 7B+ instruct model.
Configure via EXTRACTION_MODEL in .env (default: mistral:7b).
"""

from __future__ import annotations

import json
import logging
import os
import re

import httpx

from schemas.graph import (
    ExtractionResult,
    ExtractedEntity,
    ExtractedFact,
    MemoryClassification,
    NodeType,
)

logger = logging.getLogger(__name__)

_EXTRACTION_MODEL = os.environ.get("EXTRACTION_MODEL", "mistral:7b")
_OLLAMA_HOST = os.environ.get("OLLAMA_REAL_HOST", "http://localhost:11434")

_EXTRACTION_PROMPT = """\
You are a memory extraction engine. Given a conversation turn, extract:
1. ENTITIES: Named things (projects, tools, files, people, concepts, decisions, preferences).
2. FACTS: Short declarative statements that are worth remembering.
3. EPISODE_SUMMARY: A 1-2 sentence summary of the turn for a knowledge graph episode.

Respond ONLY with valid JSON in this exact format:
{{
  "entities": [
    {{"name": "string", "type": "one of: Project|Tool|File|Person|Concept|Decision|Preference", "description": "string"}}
  ],
  "facts": [
    {{"claim": "string", "classification": "one of: preference|decision|entity|fact|task|concept|ephemeral"}}
  ],
  "episode_summary": "string"
}}

Conversation turn:
USER: {prompt}
ASSISTANT: {response}

Extract only meaningful, reusable information. Skip greetings, trivial questions, and one-off speculative remarks.
"""


_NODE_TYPE_MAP = {
    "project": NodeType.PROJECT,
    "tool": NodeType.ENTITY,
    "file": NodeType.FILE,
    "person": NodeType.ENTITY,
    "concept": NodeType.CONCEPT,
    "decision": NodeType.DECISION,
    "preference": NodeType.PREFERENCE,
}


async def extract_from_turn(
    event_id: str,
    prompt: str,
    response: str,
    scope: str,
    http_client: httpx.AsyncClient | None = None,
) -> ExtractionResult:
    """
    Call the local extraction model and parse the response into an ExtractionResult.
    Returns an empty ExtractionResult if extraction fails rather than raising.
    """
    extraction_prompt = _EXTRACTION_PROMPT.format(
        prompt=prompt[:1500],
        response=response[:1500],
    )

    _client = http_client or httpx.AsyncClient(timeout=60.0)
    close_client = http_client is None

    gemini_key = os.environ.get("GEMINI_API_KEY")

    try:
        if gemini_key:
            # Call Gemini's native API directly in JSON mode
            resp = await _client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={gemini_key}",
                json={
                    "contents": [{"parts": [{"text": extraction_prompt}]}],
                    "generationConfig": {
                        "responseMimeType": "application/json"
                    }
                },
            )
            resp.raise_for_status()
            raw = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            data = _parse_json(raw)
        else:
            # Fall back to local Ollama
            resp = await _client.post(
                f"{_OLLAMA_HOST}/api/generate",
                json={
                    "model": _EXTRACTION_MODEL,
                    "prompt": extraction_prompt,
                    "stream": False,
                    "format": "json",
                },
            )
            resp.raise_for_status()
            raw = resp.json().get("response", "{}")
            data = _parse_json(raw)
    except Exception as exc:
        logger.warning("Extraction LLM call failed for event %s: %s", event_id, exc)
        return ExtractionResult(event_id=event_id, group_id=scope)
    finally:
        if close_client:
            await _client.aclose()

    entities: list[ExtractedEntity] = []
    for ent in data.get("entities", []):
        try:
            node_type = _NODE_TYPE_MAP.get(
                (ent.get("type") or "entity").lower(), NodeType.ENTITY
            )
            entities.append(ExtractedEntity(
                name=ent["name"],
                entity_type=node_type,
                description=ent.get("description"),
                source_event_id=event_id,
            ))
        except Exception:
            continue

    facts: list[ExtractedFact] = []
    for fact in data.get("facts", []):
        try:
            cls_str = (fact.get("classification") or "fact").lower()
            try:
                classification = MemoryClassification(cls_str)
            except ValueError:
                classification = MemoryClassification.FACT
            facts.append(ExtractedFact(
                claim=fact["claim"],
                classification=classification,
                source_event_id=event_id,
            ))
        except Exception:
            continue

    return ExtractionResult(
        event_id=event_id,
        entities=entities,
        facts=facts,
        episode_summary=data.get("episode_summary"),
        group_id=scope,
    )


def _parse_json(raw: str) -> dict:
    """Attempt to parse JSON, with a fallback that strips markdown fences."""
    raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Strip ```json ... ``` fences that some models add despite format:json
        match = re.search(r"```(?:json)?\s*([\s\S]+?)```", raw)
        if match:
            try:
                return json.loads(match.group(1))
            except json.JSONDecodeError:
                pass
    logger.debug("Could not parse extraction response as JSON: %s", raw[:200])
    return {}
