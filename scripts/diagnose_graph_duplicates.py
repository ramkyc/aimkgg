#!/usr/bin/env python3
"""
scripts/diagnose_graph_duplicates.py
──────────────────────────────────────
Phase 2 (graph pollution) diagnosis: READ-ONLY.

Queries Neo4j directly (bypasses Graphiti/LLM/embedder setup — only needs
the neo4j driver + credentials) for every Episodic node, groups them by
(group_id, content_signature) where content_signature is derived from the
"USER: ..." / "ASSISTANT: ..." lines that extraction_worker._build_episode_content
always appends verbatim at the end of the episode body. Those lines are a
byte-identical truncation of the original prompt/response, so two episodes
sharing one are true content duplicates — independent of anything already
deleted from SQLite.

Makes no changes. Prints a summary table (by source_description/app_id and
by group_id/scope) plus a few duplicate-group samples, and writes the full
list of episode uuids to keep/delete to a JSON file for a follow-up cleanup
script to consume.

Usage:
    python scripts/diagnose_graph_duplicates.py [--out PATH]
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

        groups: dict[str, list[dict]] = defaultdict(list)
        for ep in episodes:
            sig = _content_signature(ep["group_id"] or "", ep["content"] or "")
            groups[sig].append(ep)

        dup_groups = {sig: eps for sig, eps in groups.items() if len(eps) > 1}
        dup_episode_count = sum(len(eps) for eps in dup_groups.values())
        extra_count = sum(len(eps) - 1 for eps in dup_groups.values())

        print(f"Duplicate content groups: {len(dup_groups)}")
        print(f"Episodes involved in duplication: {dup_episode_count}")
        print(f"Extra (removable) episodes: {extra_count}")
        print()

        by_source: dict[str, dict[str, int]] = defaultdict(lambda: {"groups": 0, "extra": 0})
        by_scope: dict[str, dict[str, int]] = defaultdict(lambda: {"groups": 0, "extra": 0})
        for sig, eps in dup_groups.items():
            src = eps[0]["source_description"] or "unknown"
            scope = eps[0]["group_id"] or "unknown"
            by_source[src]["groups"] += 1
            by_source[src]["extra"] += len(eps) - 1
            by_scope[scope]["groups"] += 1
            by_scope[scope]["extra"] += len(eps) - 1

        print("── By source_description (app_id) ──")
        for src, c in sorted(by_source.items(), key=lambda kv: -kv[1]["extra"]):
            print(f"  {src:30s} groups={c['groups']:5d}  extra={c['extra']:5d}")
        print()
        print("── By group_id (scope) ──")
        for scope, c in sorted(by_scope.items(), key=lambda kv: -kv[1]["extra"]):
            print(f"  {scope:30s} groups={c['groups']:5d}  extra={c['extra']:5d}")
        print()

        # Sample a few groups for manual sanity-check
        print("── Sample duplicate groups (up to 3) ──")
        for sig, eps in list(dup_groups.items())[:3]:
            print(f"  sig={sig[:12]}...  count={len(eps)}  source={eps[0]['source_description']}  scope={eps[0]['group_id']}")
            preview = (eps[0]["content"] or "")[-200:].replace("\n", " ")
            print(f"    preview: ...{preview}")
        print()

        # Build keep/delete plan: keep earliest (first in created_at-sorted list), delete rest
        plan = {"keep": [], "delete": []}
        for sig, eps in dup_groups.items():
            plan["keep"].append(eps[0]["uuid"])
            for ep in eps[1:]:
                plan["delete"].append({
                    "uuid": ep["uuid"],
                    "name": ep["name"],
                    "group_id": ep["group_id"],
                    "source_description": ep["source_description"],
                })

        out_path = Path(args.out)
        out_path.write_text(json.dumps(plan, indent=2))
        print(f"Wrote cleanup plan ({len(plan['delete'])} episodes to delete) to {out_path}")

    finally:
        driver.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Diagnose duplicate episodes in the Neo4j graph (read-only).")
    parser.add_argument("--env", default=".env", help="Path to .env file with NEO4J_* credentials")
    parser.add_argument("--out", default="data/graph_dedup_plan.json", help="Where to write the keep/delete plan")
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()
