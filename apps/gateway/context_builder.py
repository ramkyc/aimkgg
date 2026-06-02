"""
context_builder.py
──────────────────
Takes a ContextPacket (raw retrieval results) and assembles the
[MEMORY CONTEXT] block that gets injected into the model's system prompt.

Enforces the memory budget (MAX_CONTEXT_TOKENS) by truncating lower-priority
items when the combined context would exceed the limit.

Memory hygiene applied before building:
  1. Contradiction resolution — facts with `invalid_at` set have been superseded
     by Graphiti and are silently dropped.
  2. Age decay — facts and nodes older than MEMORY_DECAY_DAYS receive a
     reduced effective confidence score, causing them to rank lower and be
     trimmed first when the budget is tight.
  3. Ephemeral suppression — facts classified as "ephemeral" are never injected
     (they carry no lasting signal).
"""

from __future__ import annotations

import math
import os
from datetime import datetime, timezone
from textwrap import shorten

from schemas.graph import ContextPacket, GraphFact
from schemas.events import MemoryContextStats
from schemas.prompts import MEMORY_BLOCK_OPEN, MEMORY_BLOCK_CLOSE


# Rough tokens ≈ chars / 4  (conservative estimate for mixed prose)
_CHARS_PER_TOKEN = 4
_MAX_CONTEXT_TOKENS = int(os.environ.get("MAX_CONTEXT_TOKENS", 1500))
_MAX_CHARS = _MAX_CONTEXT_TOKENS * _CHARS_PER_TOKEN

# After this many days, a fact's effective confidence decays toward _DECAY_FLOOR.
_DECAY_DAYS = int(os.environ.get("MEMORY_DECAY_DAYS", 90))
_DECAY_FLOOR = 0.30    # minimum effective confidence after full decay

# Facts whose *effective* confidence falls below this threshold are silently
# dropped — they are noise relative to the current query.
_MIN_FACT_CONFIDENCE = float(os.environ.get("MIN_FACT_CONFIDENCE", "0.35"))


# ── Decay & hygiene helpers ────────────────────────────────────────────────────

def _parse_ts(ts: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp (with or without Z suffix) into a UTC datetime."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _age_decay(valid_at: str | None, decay_days: int = _DECAY_DAYS) -> float:
    """
    Return a decay multiplier in [_DECAY_FLOOR, 1.0] based on how old the item is.
    Items younger than decay_days/10 days are unaffected (multiplier = 1.0).
    Items at decay_days are at _DECAY_FLOOR.  Uses cosine decay for a smooth curve.
    """
    ts = _parse_ts(valid_at)
    if ts is None:
        return 1.0
    age_days = max(0, (datetime.now(timezone.utc) - ts).days)
    if age_days == 0:
        return 1.0
    # Cosine-shaped decay: 1.0 → _DECAY_FLOOR over decay_days
    ratio = min(age_days / decay_days, 1.0)
    decay = _DECAY_FLOOR + (1.0 - _DECAY_FLOOR) * 0.5 * (1.0 + math.cos(math.pi * ratio))
    return round(decay, 4)


def _effective_confidence(confidence: float, valid_at: str | None) -> float:
    return confidence * _age_decay(valid_at)


def _filter_valid_facts(facts: list[GraphFact]) -> list[GraphFact]:
    """
    Drop facts that have been superseded (invalid_at is set — Graphiti marks
    these when a newer episode contradicts them) or classified as ephemeral.
    """
    kept = []
    for f in facts:
        if f.invalid_at is not None:
            continue                          # contradiction resolution: superseded
        claim_lower = f.claim.lower()
        if "ephemeral" in claim_lower:
            continue                          # belt-and-suspenders: skip ephemeral noise
        kept.append(f)
    return kept


def _token_estimate(text: str) -> int:
    return len(text) // _CHARS_PER_TOKEN


def build_context_block(packet: ContextPacket) -> tuple[str, MemoryContextStats]:
    """
    Build the injected [MEMORY CONTEXT] block from a ContextPacket.

    Returns:
        (context_block: str, stats: MemoryContextStats)

    Budget enforcement order (most valuable first):
        1. Facts (most structured, highest signal) — superseded & ephemeral are dropped
        2. Episodes (recent conversation summaries)
        3. Nodes (entity names/summaries) — age-decayed
        4. Snippets (raw text — lowest priority)
    """
    lines: list[str] = [MEMORY_BLOCK_OPEN]
    budget_chars = _MAX_CHARS - len(MEMORY_BLOCK_OPEN) - len(MEMORY_BLOCK_CLOSE) - 10

    stats = MemoryContextStats()

    # ── 1. Known facts ─────────────────────────────────────────────────────────
    # Apply contradiction resolution + age decay before consuming budget.
    # Drop facts below the minimum confidence threshold (likely off-topic noise).
    valid_facts = _filter_valid_facts(packet.facts)
    valid_facts = [
        f for f in valid_facts
        if _effective_confidence(f.confidence, f.valid_at) >= _MIN_FACT_CONFIDENCE
    ]
    valid_facts.sort(
        key=lambda f: _effective_confidence(f.confidence, f.valid_at),
        reverse=True,
    )

    if valid_facts:
        fact_lines: list[str] = []
        for fact in valid_facts:
            line = f"- {fact.claim}"
            if budget_chars - len(line) < 0:
                break
            fact_lines.append(line)
            budget_chars -= len(line)
            stats.facts += 1
        if fact_lines:
            lines.append("Known facts:")
            lines.extend(fact_lines)
            lines.append("")

    # ── 2. Recent episodes ─────────────────────────────────────────────────────
    if packet.episodes:
        ep_lines: list[str] = []
        for ep in packet.episodes:
            summary = shorten(ep.summary, width=300, placeholder="…")
            ts = ep.timestamp[:10] if ep.timestamp else ""
            line = f"- {summary}" + (f"  [{ts}]" if ts else "")
            if budget_chars - len(line) < 0:
                break
            ep_lines.append(line)
            budget_chars -= len(line)
            stats.episodes += 1
        if ep_lines:
            lines.append("Recent sessions:")
            lines.extend(ep_lines)
            lines.append("")

    # ── 3. Entity nodes ── age-decayed, highest effective confidence first ────────
    decayed_nodes = sorted(
        packet.nodes,
        key=lambda n: _effective_confidence(n.confidence, n.created_at),
        reverse=True,
    )
    if decayed_nodes:
        node_lines: list[str] = []
        for node in decayed_nodes:
            desc = node.summary or ""
            line = f"- {node.name}" + (f": {shorten(desc, 150, placeholder='…')}" if desc else "")
            if budget_chars - len(line) < 0:
                break
            node_lines.append(line)
            budget_chars -= len(line)
            stats.nodes += 1
        if node_lines:
            lines.append("Related entities:")
            lines.extend(node_lines)
            lines.append("")

    # ── 4. Transcript snippets (last resort) ──────────────────────────────────
    # Only inject when the graph returned nothing useful. If facts or episodes
    # are present, they already cover the signal; snippets would just add noise
    # and consume budget that could have been used for higher-quality items.
    if packet.snippets and stats.facts == 0 and stats.episodes == 0:
        snip_lines: list[str] = []
        for snippet in packet.snippets:
            line = shorten(snippet, width=400, placeholder="…")
            if budget_chars - len(line) < 0:
                break
            snip_lines.append(f"- {line}")
            budget_chars -= len(line)
            stats.snippets += 1
        if snip_lines:
            lines.append("Relevant past context:")
            lines.extend(snip_lines)
            lines.append("")

    lines.append(MEMORY_BLOCK_CLOSE)

    # If nothing was retrieved, return a minimal block so the template still renders
    total = stats.facts + stats.nodes + stats.episodes + stats.snippets
    if total == 0:
        block = f"{MEMORY_BLOCK_OPEN}\n(No relevant memory found for this query)\n{MEMORY_BLOCK_CLOSE}"
    else:
        block = "\n".join(lines)

    return block, stats
