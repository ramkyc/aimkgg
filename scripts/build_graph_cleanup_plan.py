#!/usr/bin/env python3
"""
scripts/build_graph_cleanup_plan.py
──────────────────────────────────────
Phase 2 (graph pollution) — final plan builder. READ-ONLY.

Supersedes diagnose_graph_duplicates.py's plan output, which conflated
Cowork bookkeeping noise with genuine content duplicates. This script
applies the corrected two-category split:

  1. NOISE  — episode's source_description == 'cowork' AND its content
     contains one of the known Cowork internal wrapper/bookkeeping
     markers (<observed_from_primary_session>, <tool_result,
     <function_results>, <system-reminder>, MODE SWITCH: PROGRESS
     SUMMARY). These are never real conversation turns. ALL copies are
     marked for full deletion — no keeper.

     The marker check is scoped to source_description == 'cowork'
     specifically because these markers are Claude/Cowork tool-call
     wrapper artifacts. A manual check found 34 Perplexity episodes
     that coincidentally matched '<system-reminder>' in truncated
     content but were genuine recurring user queries (a daily stock
     watchlist briefing) — those must NOT be purged as noise, they
     should flow into bucket 2 like any other content.

  2. Everything else — grouped by (group_id, content_signature) as in
     diagnose_graph_duplicates.py. Groups with >1 episode: keep the
     earliest (by created_at), mark the rest for deletion as
     duplicates.

Makes no graph changes. Prints a summary and writes
data/graph_cleanup_plan.json with three uuid lists: keep, delete_noise,
delete_duplicate (delete_noise and delete_duplicate can be safely
concatenated for the actual removal step, but are kept separate here
for reporting/verification purposes).

Usage:
    python scripts/build_graph_cleanup_plan.py [--out PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from neo4j import GraphDatabase  # noqa: E402

_TURN_RE = re.compile(r"USER: .*?\nASSISTANT: .*", re.DOTALL)

_NOISE_MARKERS = (
    "<observed_from_primary_session>",
    "<tool_result",
    "<function_results>",
    "<system-reminder>",
    "--- MODE SWITCH: PROGRESS SUMMARY ---",
    "Condense the tool payload below to under",
)


def _load_env(env_path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not env_path.exists():
        return env
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k] = v.strip().strip("'").strip('"')
    return env


def _content_signature(group_id: str, content: str) -> str:
    m = _TURN_RE.search(content or "")
    turn_text = m.group(0) if m else (content or "")
    key = f"{group_id}|{turn_text}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _is_cowork_noise(source_description: str | None, content: str | None) -> bool:
    if source_description != "cowork":
        return False
    text = content or ""
    return any(marker in text for marker in _NOISE_MARKERS)


def run(args: argparse.Namespace) -> None:
    env = _load_env(Path(args.env))
    uri = os.environ.get("NEO4J_URI") or env.get("NEO4J_URI", "bolt://localhost:7687")
    user = os.environ.get("NEO4J_USER") or env.get("NEO4J_USER", "neo4j")
    password = os.environ.get("NEO4J_PASSWORD") or env.get("NEO4J_PASSWORD")
    if not password:
        print("ERROR: NEO4J_PASSWORD not found in env or .env", file=sys.stderr)
        sys.exit(1)

    driver = GraphDatabase.driver(uri, auth=(user, password))
    try:
        with driver.session() as session:
            result = session.run(
                """
                MATCH (e:Episodic)
                RETURN e.uuid AS uuid, e.name AS name, e.group_id AS group_id,
                       e.source_description AS source_description,
                       e.content AS content, e.created_at AS created_at
                ORDER BY e.created_at ASC
                """
            )
            episodes = [dict(r) for r in result]

        total = len(episodes)
        print(f"Total episodes in graph: {total}")

        noise: list[dict] = []
        clean: list[dict] = []
        for ep in episodes:
            if _is_cowork_noise(ep["source_description"], ep["content"]):
                noise.append(ep)
            else:
                clean.append(ep)

        print(f"Noise episodes (cowork wrapper/bookkeeping, full purge): {len(noise)}")
        print(f"Non-noise episodes (candidates for dedup pass): {len(clean)}")
        print()

        groups: dict[str, list[dict]] = defaultdict(list)
        for ep in clean:
            sig = _content_signature(ep["group_id"] or "", ep["content"] or "")
            groups[sig].append(ep)

        dup_groups = {sig: eps for sig, eps in groups.items() if len(eps) > 1}
        extra_count = sum(len(eps) - 1 for eps in dup_groups.values())
        unique_count = len(groups) - len(dup_groups)  # groups of size 1

        print(f"Duplicate content groups among non-noise episodes: {len(dup_groups)}")
        print(f"Extra (removable) duplicate episodes: {extra_count}")
        print(f"Final unique real-content episodes after dedup: {len(groups)}")
        print()

        by_source: dict[str, dict[str, int]] = defaultdict(lambda: {"groups": 0, "extra": 0})
        for sig, eps in dup_groups.items():
            src = eps[0]["source_description"] or "unknown"
            by_source[src]["groups"] += 1
            by_source[src]["extra"] += len(eps) - 1
        print("── Duplicate extras by source_description ──")
        for src, c in sorted(by_source.items(), key=lambda kv: -kv[1]["extra"]):
            print(f"  {src:30s} groups={c['groups']:5d}  extra={c['extra']:5d}")
        print()

        # Sanity-check: how many of the previously-flagged 34 ambiguous
        # perplexity episodes land in noise vs. clean under the corrected rule
        pplx_marker_matches = [
            ep for ep in episodes
            if ep["source_description"] != "cowork"
            and any(m in (ep["content"] or "") for m in _NOISE_MARKERS)
        ]
        print(f"Non-cowork episodes matching a noise marker (now routed to dedup, not purge): {len(pplx_marker_matches)}")
        print()

        keep_uuids = []
        delete_duplicate = []
        for sig, eps in groups.items():
            keep_uuids.append(eps[0]["uuid"])
            for ep in eps[1:]:
                delete_duplicate.append({
                    "uuid": ep["uuid"],
                    "name": ep["name"],
                    "group_id": ep["group_id"],
                    "source_description": ep["source_description"],
                })

        delete_noise = [
            {
                "uuid": ep["uuid"],
                "name": ep["name"],
                "group_id": ep["group_id"],
                "source_description": ep["source_description"],
            }
            for ep in noise
        ]

        plan = {
            "total_episodes": total,
            "keep": keep_uuids,
            "delete_noise": delete_noise,
            "delete_duplicate": delete_duplicate,
            "final_episode_count": len(keep_uuids),
        }

        out_path = Path(args.out)
        out_path.write_text(json.dumps(plan, indent=2))
        print(f"Wrote cleanup plan to {out_path}")
        print(f"  keep:             {len(keep_uuids)}")
        print(f"  delete_noise:     {len(delete_noise)}")
        print(f"  delete_duplicate: {len(delete_duplicate)}")
        print(f"  total to delete:  {len(delete_noise) + len(delete_duplicate)}")
        print(f"  sanity: keep + delete = {len(keep_uuids) + len(delete_noise) + len(delete_duplicate)} (should equal {total})")

    finally:
        driver.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the corrected noise/duplicate cleanup plan (read-only).")
    parser.add_argument("--env", default=".env", help="Path to .env file with NEO4J_* credentials")
    parser.add_argument("--out", default="data/graph_cleanup_plan.json", help="Where to write the plan")
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()
