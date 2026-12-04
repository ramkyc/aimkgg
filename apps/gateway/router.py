"""
router.py
─────────
FastAPI route handlers for the Memory Gateway.

Endpoints:
  POST /chat      — Memory-augmented model request (main entrypoint)
  POST /ingest    — Bulk import of past transcripts
  POST /retrieve  — Context retrieval only (no model call)
  GET  /memory/entities  — Search entities in the graph
  GET  /memory/facts     — Search facts in the graph
  GET  /health    — Health check for gateway + graph + DB
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
import uuid
from typing import Any

from pathlib import Path

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from apps.gateway.context_builder import build_context_block
from apps.retriever.event_summarizer import summarize_turn
from apps.gateway.prompt_template import (
    build_augmented_prompt,
    resolve_endpoint,
    to_ollama_payload,
    to_openai_payload,
)
from apps.retriever.scope_resolver import resolve_namespaces
from schemas.events import (
    ChatRequest,
    ChatResponse,
    EventRecord,
    IngestRequest,
    IngestResponse,
    LatencyStats,
    MemoryContextStats,
    RetrieveRequest,
    RetrieveResponse,
)
from schemas.graph import ContextPacket, GraphEpisode, GraphFact, GraphNode

logger = logging.getLogger(__name__)
router = APIRouter()

_DEFAULT_RETRIEVAL_TIMEOUT_S = float(os.getenv("RETRIEVAL_TIMEOUT_S") or "20.0")

SEARCH_TIMEOUTS_S: dict[str, float] = {
    "facts": _DEFAULT_RETRIEVAL_TIMEOUT_S,
    "nodes": _DEFAULT_RETRIEVAL_TIMEOUT_S,
    "episodes": _DEFAULT_RETRIEVAL_TIMEOUT_S,
    "snippets": _DEFAULT_RETRIEVAL_TIMEOUT_S,
}


# ── Helpers ────────────────────────────────────────────────────────────────────

def get_graph_client(request: Request):
    return request.app.state.graph_client


def get_db(request: Request):
    return request.app.state.db


def get_transcript_search(request: Request):
    return request.app.state.transcript_search


def get_http_client(request: Request) -> httpx.AsyncClient:
    return request.app.state.http_client


async def _run_timed_search(name: str, coro: Any) -> tuple[Any, int]:
    """Run a single retrieval search under its configured timeout."""
    limit = SEARCH_TIMEOUTS_S.get(name, _DEFAULT_RETRIEVAL_TIMEOUT_S)
    t0 = time.monotonic()
    try:
        async with asyncio.timeout(limit):
            result = await coro
        return result, int((time.monotonic() - t0) * 1000)
    except TimeoutError:
        duration_ms = int((time.monotonic() - t0) * 1000)
        logger.warning("Retrieval search %s timed out after %ss", name, limit)
        return [], duration_ms
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        duration_ms = int((time.monotonic() - t0) * 1000)
        logger.warning("Retrieval search %s failed: %s", name, exc)
        return [], duration_ms


async def _retrieve_context(
    graph_client,
    transcript_search,
    prompt: str,
    namespaces: list[str],
    primary_namespace: str,
) -> ContextPacket:
    """Run all retrieval calls in parallel and return a ContextPacket."""
    t0 = time.monotonic()

    (
        (facts_raw, facts_ms),
        (nodes_raw, nodes_ms),
        (episodes_raw, episodes_ms),
        (snippets_clean, snippets_ms),
    ) = await asyncio.gather(
        _run_timed_search("facts", graph_client.search_facts(prompt, namespaces)),
        _run_timed_search("nodes", graph_client.search_nodes(prompt, namespaces)),
        _run_timed_search("episodes", graph_client.get_episodes(primary_namespace, query=prompt)),
        _run_timed_search("snippets", transcript_search.search(prompt, scope=primary_namespace)),
    )

    total_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        "Retrieval complete: facts=%dms nodes=%dms episodes=%dms snippets=%dms",
        facts_ms,
        nodes_ms,
        episodes_ms,
        snippets_ms,
    )

    facts = [GraphFact(**f) for f in facts_raw]
    nodes = [GraphNode(**n) for n in nodes_raw]
    episodes = [GraphEpisode(**e) for e in episodes_raw]

    return ContextPacket(
        scope=primary_namespace,
        facts=facts,
        nodes=nodes,
        episodes=episodes,
        snippets=snippets_clean,
        retrieval_latency_ms=total_ms,
    )


async def _call_model(
    http_client: httpx.AsyncClient,
    target_model: str,
    augmented,
    base_url: str,
    api_style: str,
) -> str:
    """Forward the augmented prompt to the target model and return the response text."""
    if api_style == "ollama":
        payload = to_ollama_payload(augmented, target_model)
        resp = await http_client.post(
            f"{base_url}/api/chat",
            json=payload.model_dump(),
            timeout=120.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("message", {}).get("content", "")

    elif api_style in ("openai", "anthropic"):
        payload = to_openai_payload(augmented, target_model)
        resp = await http_client.post(
            f"{base_url}/chat/completions",
            json=payload.model_dump(),
            timeout=120.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"]

    else:
        raise ValueError(f"Unknown API style: {api_style}")


def _queue_extraction(db, graph_client, event_id: str) -> None:
    """Mark event for extraction — the worker picks it up from the queue."""
    # The extraction worker polls SQLite for extracted=0 rows.
    # No additional queuing needed for Phase 1.
    pass


# ── Routes ─────────────────────────────────────────────────────────────────────

@router.post("/chat", response_model=ChatResponse)
async def chat(
    req: ChatRequest,
    background_tasks: BackgroundTasks,
    graph_client=Depends(get_graph_client),
    db=Depends(get_db),
    transcript_search=Depends(get_transcript_search),
    http_client: httpx.AsyncClient = Depends(get_http_client),
) -> ChatResponse:
    """
    Main endpoint: receive a prompt, retrieve memory, augment, forward to model, store result.
    """
    t_start = time.monotonic()
    event_id = str(uuid.uuid4())
    conversation_id = req.conversation_id or str(uuid.uuid4())

    # 1. Resolve memory namespaces
    namespaces = resolve_namespaces(req.scope, req.app_id, req.cwd)
    primary_ns = namespaces[0] if namespaces else req.scope

    # 2. Retrieve context
    packet = await _retrieve_context(graph_client, transcript_search, req.prompt, namespaces, primary_ns)
    retrieval_ms = packet.retrieval_latency_ms

    # 3. Build context block and augmented prompt
    memory_block, mem_stats = build_context_block(packet)
    augmented = build_augmented_prompt(req.prompt, memory_block, req.target_model)

    # 4. Resolve model endpoint
    api_style, base_url = resolve_endpoint(req.target_model)

    # 5. Call model
    t_model = time.monotonic()
    try:
        response_text = await _call_model(http_client, req.target_model, augmented, base_url, api_style)
    except Exception as exc:
        logger.error("Model call failed for event %s: %s", event_id, exc)
        raise HTTPException(status_code=502, detail=f"Model call failed: {exc}")
    model_ms = int((time.monotonic() - t_model) * 1000)
    total_ms = int((time.monotonic() - t_start) * 1000)

    # 6. Store event synchronously (include injection telemetry)
    record = EventRecord(
        event_id=event_id,
        agent_id=req.agent_id,
        app_id=req.app_id,
        session_id=req.session_id,
        conversation_id=conversation_id,
        scope=primary_ns,
        cwd=req.cwd,
        prompt=req.prompt,
        response=response_text,
        model_used=req.target_model,
        tags=req.tags,
        request_type="chat",
        mem_facts=mem_stats.facts,
        mem_nodes=mem_stats.nodes,
        mem_episodes=mem_stats.episodes,
        mem_snippets=mem_stats.snippets,
        retrieval_ms=retrieval_ms,
    )
    await db.save_event(record)

    # 7. Queue async extraction
    background_tasks.add_task(_queue_extraction, db, graph_client, event_id)

    return ChatResponse(
        response=response_text,
        event_id=event_id,
        memory_context_used=mem_stats,
        latency_ms=LatencyStats(
            retrieval_ms=retrieval_ms,
            model_ms=model_ms,
            total_ms=total_ms,
        ),
    )


def _content_hash(source_app: str, turn) -> str:
    """
    Deterministic hash derived from content, used as the dedup key for
    /ingest — NOT as event_id. event_id stays a random UUID per row (matching
    the ~26k+ legacy rows already stored that way); content_hash is a
    separate column so re-POSTing the same turn (e.g. a nightly exporter that
    re-sends full history with no dedup state of its own) can be matched
    against both old and new rows via content_hash_exists().
    """
    key = f"{source_app}|{turn.session_id}|{turn.prompt}|{turn.response}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


@router.post("/ingest", response_model=IngestResponse)
async def ingest(
    req: IngestRequest,
    db=Depends(get_db),
    http_client: httpx.AsyncClient = Depends(get_http_client),
) -> IngestResponse:
    """Bulk import past conversation transcripts. Duplicate (source_app,
    session_id, prompt, response) turns are skipped — see _content_hash."""
    event_ids: list[str] = []
    for turn in req.events:
        content_hash = _content_hash(req.source_app, turn)
        if await db.content_hash_exists(content_hash):
            continue

        # Generate summary inline — ingest is not latency-sensitive and we want
        # event_summary to be populated immediately so snippet search is never
        # working with a partially-written corpus.
        summary = await summarize_turn(turn.prompt, turn.response, http_client)

        record = EventRecord(
            agent_id=turn.agent_id,
            app_id=req.source_app,
            session_id=turn.session_id,
            scope=req.scope,
            prompt=turn.prompt,
            response=turn.response,
            timestamp=turn.timestamp,
            tags=turn.tags,
            extracted=False,
            event_summary=summary,
            content_hash=content_hash,
        )
        await db.save_event(record)
        event_ids.append(record.event_id)

    return IngestResponse(accepted=len(event_ids), event_ids=event_ids)


@router.post("/retrieve", response_model=RetrieveResponse)
async def retrieve(
    req: RetrieveRequest,
    db=Depends(get_db),
    graph_client=Depends(get_graph_client),
    transcript_search=Depends(get_transcript_search),
) -> RetrieveResponse:
    """Return context packet only — no model call. Useful for debugging and MCP injection."""
    namespaces = resolve_namespaces(req.scope, req.app_id, req.cwd)
    primary_ns = namespaces[0] if namespaces else req.scope
    packet = await _retrieve_context(graph_client, transcript_search, req.prompt, namespaces, primary_ns)
    block, stats = build_context_block(packet)

    # Log this retrieval so the dashboard can show what was injected via MCP/Claude
    record = EventRecord(
        agent_id=req.app_id,
        app_id=req.app_id,
        scope=primary_ns,
        cwd=req.cwd,
        prompt=req.prompt,
        response="[retrieve-only — no model response]",
        request_type="retrieve",
        mem_facts=stats.facts,
        mem_nodes=stats.nodes,
        mem_episodes=stats.episodes,
        mem_snippets=stats.snippets,
        retrieval_ms=packet.retrieval_latency_ms,
        extracted=True,  # nothing to extract from a retrieve-only call
    )
    await db.save_event(record)

    return RetrieveResponse(
        context_block=block,
        memory_context_used=stats,
        latency_ms=packet.retrieval_latency_ms,
    )


@router.get("/memory/entities")
async def memory_entities(
    query: str = Query(...),
    scope: str = Query("global:work"),
    graph_client=Depends(get_graph_client),
) -> dict:
    namespaces = [scope]
    nodes = await graph_client.search_nodes(query, namespaces, limit=10)
    return {"scope": scope, "query": query, "results": nodes}


@router.get("/memory/facts")
async def memory_facts(
    query: str = Query(...),
    scope: str = Query("global:work"),
    graph_client=Depends(get_graph_client),
) -> dict:
    namespaces = [scope]
    facts = await graph_client.search_facts(query, namespaces, limit=10)
    return {"scope": scope, "query": query, "results": facts}


@router.get("/health")
async def health(
    graph_client=Depends(get_graph_client),
    db=Depends(get_db),
) -> dict:
    """Return health status of all subsystems."""
    graph_ok = graph_client._graphiti is not None
    db_ok = await db.health_check()
    return {
        "status": "ok" if (graph_ok and db_ok) else "degraded",
        "graph": "connected" if graph_ok else "disconnected",
        "db": "ok" if db_ok else "error",
    }


# ── Admin endpoints ────────────────────────────────────────────────────────────

@router.get("/admin", response_class=HTMLResponse, include_in_schema=False)
async def admin_dashboard() -> HTMLResponse:
    """Serve the admin dashboard HTML page."""
    html_path = Path(__file__).parent / "admin.html"
    if not html_path.exists():
        raise HTTPException(status_code=404, detail="admin.html not found")
    return HTMLResponse(content=html_path.read_text(), status_code=200)


@router.get("/admin/stats")
async def admin_stats(db=Depends(get_db)) -> dict:
    """Aggregate ingestion and extraction stats for the admin dashboard."""
    return await db.get_admin_stats()


@router.get("/admin/events")
async def admin_events(
    db=Depends(get_db),
    limit: int = Query(30, ge=1, le=200),
    scope: str | None = Query(None),
    app_id: str | None = Query(None),
    extracted: bool | None = Query(None),
) -> dict:
    """Recent events feed with optional filters."""
    events = await db.get_recent_events(
        limit=limit, scope=scope, app_id=app_id, extracted=extracted
    )
    return {"count": len(events), "events": events}


@router.get("/admin/injections")
async def admin_injections(
    db=Depends(get_db),
    limit: int = Query(30, ge=1, le=100),
    scope: str | None = Query(None),
) -> dict:
    """
    Recent retrieval + injection events — both /chat and /retrieve calls.
    Shows exactly what memory context was injected per request, with latency.
    """
    injections = await db.get_recent_injections(limit=limit, scope=scope)
    return {"count": len(injections), "injections": injections}
