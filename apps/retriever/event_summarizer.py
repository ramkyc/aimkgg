"""
event_summarizer.py
───────────────────
Generates a compact summary of a single conversation turn at ingest time.

The summary is stored in events.event_summary and used by TranscriptSearch
instead of raw prompt+response text, so snippet retrieval returns the answer
rather than a truncated version of the question.

Uses mistral:7b via the Ollama /api/generate endpoint (same model used for
extraction). Called synchronously (inline, not as a background task) during
ingest so there is never a window where event_summary is NULL for a new event.

Falls back to None on any Ollama failure — callers must handle None gracefully
(TranscriptSearch falls back to the raw response text in that case).
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

_OLLAMA_BASE = os.environ.get("EMBEDDING_BASE_URL", "http://localhost:11434").rstrip("/")
_SUMMARIZE_MODEL = os.environ.get("SUMMARIZE_MODEL", "mistral:7b")
_GENERATE_URL = f"{_OLLAMA_BASE}/api/generate"

# Hard caps to keep Ollama prompt small — summaries don't need the full text
_MAX_PROMPT_CHARS = 1000
_MAX_RESPONSE_CHARS = 2000

_SYSTEM_PROMPT = (
    "You are a memory compaction assistant. "
    "Summarize the following conversation turn in 2-4 sentences. "
    "Focus on: what was asked or discussed, what decision or answer was reached, "
    "and any specific values, names, config details, or code facts mentioned. "
    "Be concrete and precise. Omit greetings, filler, and meta-commentary."
)


async def summarize_turn(
    prompt: str,
    response: str,
    client: httpx.AsyncClient,
) -> str | None:
    """
    Summarize a single prompt/response turn via Ollama.

    Returns a short summary string, or None if Ollama is unreachable or fails.
    The caller is responsible for handling None (e.g. fall back to raw response text).
    """
    body = (
        f"USER: {prompt[:_MAX_PROMPT_CHARS]}\n\n"
        f"ASSISTANT: {response[:_MAX_RESPONSE_CHARS]}"
    )
    payload = {
        "model": _SUMMARIZE_MODEL,
        "system": _SYSTEM_PROMPT,
        "prompt": body,
        "stream": False,
    }
    try:
        resp = await client.post(_GENERATE_URL, json=payload, timeout=60.0)
        resp.raise_for_status()
        summary = resp.json().get("response", "").strip()
        if not summary:
            logger.warning("summarize_turn: Ollama returned empty response")
            return None
        return summary
    except httpx.ConnectError:
        logger.warning("summarize_turn: Ollama not reachable at %s — skipping summary", _OLLAMA_BASE)
        return None
    except httpx.HTTPStatusError as exc:
        logger.error("summarize_turn: HTTP %s from Ollama: %s", exc.response.status_code, exc)
        return None
    except Exception as exc:
        logger.error("summarize_turn: unexpected error: %s", exc)
        return None
