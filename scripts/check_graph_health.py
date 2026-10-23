#!/usr/bin/env python3
"""
scripts/check_graph_health.py
──────────────────────────────────
Read-only health check for the two pollution patterns fixed in the 2026-07-18
cleanup (see CLAUDE.md history): Cowork bookkeeping noise leaking into the
graph, and duplicate-content episodes piling up from re-imports.

Cheap enough to run daily (or after any bulk import). Exits 0 and prints
"OK" when clean; exits 1 and prints what to look at when something needs
attention — at that point, hand the output to Claude to re-run the
cleanup scripts (build_graph_cleanup_plan.py + execute_graph_cleanup.py).

Checks:
  1. SQLite: any app_id='cowork' rows (extracted or not) matching a known
     noise marker — should always be 0. Non-zero means _is_tool_noise()
     in import_cowork_sessions.py missed a new noise pattern, or a bulk
     import bypassed it.
  2. SQLite: size of the not-yet-extracted backlog, by app_id — a growing
     backlog is not itself a problem, but a *stuck* backlog (not shrinking
     across runs) suggests the extraction worker is down or wedged.
  3. Neo4j: any episode whose source_description='cowork' AND content
     matches a noise marker — should always be 0.
  4. Neo4j: duplicate-content groups (same group_id + same USER/ASSISTANT
     tail text) — some are expected (recurring queries like daily
     briefings legitimately repeat), but a large/growing count signals a
     re-import or dedup regression.

Usage:
    python scripts/check_graph_health.py [--env PATH] [--db PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

_NOISE_MARKERS = (
    "<observed_from_primary_session>",
    "<tool_result",
    "<function_results>",
    "<system-reminder>",
    "--- MODE SWITCH: PROGRESS SUMMARY ---",
    "Condense the tool payload below to under",
)

_TURN_RE = re.compile(r"USER: .*?\nASSISTANT: .*", re.DOTALL)

# A duplicate-group count below this is treated as "normal churn" (recurring
# queries, e.g. a daily briefing) rather than a pollution signal.
_DUP_GROUP_WARN_THRESHOLD = 50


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


def check_sqlite(db_path: Path) -> bool:
    print("── SQLite ──")
    ok = True
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        where_clause = " OR ".join(["prompt LIKE ?", "response LIKE ?"] * len(_NOISE_MARKERS))
        params: list[str] = []
        for marker in _NOISE_MARKERS:
            like = f"%{marker}%"
            params.extend([like, like])
        noise_count = conn.execute(
            f"SELECT COUNT(*) FROM events WHERE app_id='cowork' AND ({where_clause})", params
        ).fetchone()[0]
        if noise_count:
            ok = False
            print(f"  ✗ {noise_count} cowork rows match a known noise marker (expected 0)")
            print("    -> _is_tool_noise() in import_cowork_sessions.py may have missed a pattern,")
            print("       or a bulk import bypassed it. Run scripts/purge_sqlite_noise_rows.py --dry-run to inspect.")
        else:
            print("  OK  no noise-marker rows in events")

        backlog = dict(conn.execute(
            "SELECT app_id, COUNT(*) FROM events WHERE extracted=0 GROUP BY app_id"
        ).fetchall())
        total_backlog = sum(backlog.values())
        print(f"  Pending extraction: {total_backlog} total  {backlog if backlog else '{}'}")
        if total_backlog > 500:
            print("    -> large backlog: fine if actively shrinking (extraction worker is sequential"
                  " and rate-limited by Ollama), but check it's not stuck — re-run this script later"
                  " and compare the number.")
    finally:
        conn.close()
    return ok


def check_neo4j(env_path: Path) -> bool:
    print("── Neo4j ──")
    try:
        from neo4j import GraphDatabase
    except ImportError:
        print("  SKIP  neo4j driver not installed in this environment")
        return True

    env = _load_env(env_path)
    uri = os.environ.get("NEO4J_URI") or env.get("NEO4J_URI", "bolt://localhost:7687")
    user = os.environ.get("NEO4J_USER") or env.get("NEO4J_USER", "neo4j")
    password = os.environ.get("NEO4J_PASSWORD") or env.get("NEO4J_PASSWORD")
    if not password:
        print("  SKIP  NEO4J_PASSWORD not found in env or .env")
        return True

    ok = True
    driver = GraphDatabase.driver(uri, auth=(user, password))
    try:
        with driver.session() as session:
            result = session.run(
                """
                MATCH (e:Episodic)
                RETURN e.uuid AS uuid, e.group_id AS group_id,
                       e.source_description AS source_description, e.content AS content
                """
            )
            episodes = [dict(r) for r in result]

        total = len(episodes)
        noise = [
            ep for ep in episodes
            if ep["source_description"] == "cowork"
            and any(m in (ep["content"] or "") for m in _NOISE_MARKERS)
        ]
        if noise:
            ok = False
            print(f"  ✗ {len(noise)} / {total} episodes are cowork noise (expected 0)")
            print("    -> the SQLite backlog probably still contains noise rows that got extracted")
            print("       before scripts/purge_sqlite_noise_rows.py ran, or a new noise pattern exists.")
        else:
            print(f"  OK  0 noise episodes ({total} total)")

        groups: dict[str, list[dict]] = defaultdict(list)
        for ep in episodes:
            if ep in noise:
                continue
            m = _TURN_RE.search(ep["content"] or "")
            turn_text = m.group(0) if m else (ep["content"] or "")
            sig = hashlib.sha256(f"{ep['group_id'] or ''}|{turn_text}".encode()).hexdigest()
            groups[sig].append(ep)

        dup_groups = {sig: eps for sig, eps in groups.items() if len(eps) > 1}
        extra = sum(len(eps) - 1 for eps in dup_groups.values())
        if len(dup_groups) > _DUP_GROUP_WARN_THRESHOLD:
            ok = False
            print(f"  ✗ {len(dup_groups)} duplicate-content groups, {extra} extra episodes"
                  f" (threshold: {_DUP_GROUP_WARN_THRESHOLD} groups)")
            print("    -> some duplication from recurring queries (daily briefings etc.) is normal;")
            print("       this many suggests a re-import or a dedup regression at /ingest.")
        else:
            print(f"  OK  {len(dup_groups)} duplicate-content groups, {extra} extra episodes"
                  f" (within normal range for recurring queries)")
    finally:
        driver.close()
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only health check for graph/SQLite pollution.")
    parser.add_argument("--env", default=".env")
    parser.add_argument("--db", default=os.environ.get("SQLITE_PATH", "data/sqlite/transcripts.db"))
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"ERROR: DB not found: {db_path}", file=sys.stderr)
        sys.exit(2)

    sqlite_ok = check_sqlite(db_path)
    print()
    neo4j_ok = check_neo4j(Path(args.env))
    print()

    if sqlite_ok and neo4j_ok:
        print("Result: OK — no pollution detected.")
        sys.exit(0)
    else:
        print("Result: ATTENTION NEEDED — see ✗ items above.")
        sys.exit(1)


if __name__ == "__main__":
    main()
