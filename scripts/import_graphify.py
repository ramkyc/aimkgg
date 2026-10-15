#!/usr/bin/env python3
"""
import_graphify.py
──────────────────
Ingest graphify codebase knowledge graphs into the aimkgg memory gateway.

For each configured project, reads:
  - graphify-out/graph.json       → top god nodes by edge degree
  - graphify-out/GRAPH_REPORT.md  → named community list

Generates two structured "turns" per project and POSTs them to /ingest.
Re-ingests automatically when GRAPH_REPORT.md mtime changes.

Usage
─────
  # Import all projects with changed graphs (idempotent)
  python scripts/import_graphify.py

  # Dry run — show what would be sent without posting
  python scripts/import_graphify.py --dry-run

  # Force re-import every project (ignores mtime state)
  python scripts/import_graphify.py --reset

  # Single project only
  python scripts/import_graphify.py --project fyers_crk

  # Custom gateway URL
  python scripts/import_graphify.py --gateway http://localhost:9000
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

try:
    import httpx
except ImportError:
    print("ERROR: install httpx:  uv pip install httpx", file=sys.stderr)
    sys.exit(1)

# ── Constants ──────────────────────────────────────────────────────────────────

SCRIPT_DIR   = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
STATE_FILE   = PROJECT_ROOT / "data" / "graphify_imported.json"
GATEWAY_URL  = os.environ.get("GATEWAY_URL", "http://localhost:9000")
TOP_N_NODES  = 12   # god nodes to surface per project
POLITE_DELAY = 0.2  # seconds between POSTs


# ── Project registry ───────────────────────────────────────────────────────────

@dataclass
class ProjectConfig:
    name: str
    graphify_out: Path
    scope: str


PROJECTS: list[ProjectConfig] = [
    ProjectConfig(
        name        = "fyers_crk/openalgo",
        graphify_out = Path.home() / "Developer/fyers_crk/openalgo/graphify-out",
        scope       = "project:fyers_crk",
    ),
    ProjectConfig(
        name        = "fyers_cs/openalgo",
        graphify_out = Path.home() / "Developer/fyers_cs/graphify-out",
        scope       = "project:fyers_cs",
    ),
    ProjectConfig(
        name        = "options_data",
        graphify_out = Path.home() / "Developer/options_data/graphify-out",
        scope       = "project:options_data",
    ),
    ProjectConfig(
        name        = "aimkgg",
        graphify_out = Path.home() / "Developer/aimkgg/graphify-out",
        scope       = "project:aimkgg",
    ),
    ProjectConfig(
        name        = "crk_fyers",
        graphify_out = Path.home() / "Developer/crk_fyers/graphify-out",
        scope       = "project:crk_fyers",
    ),
    ProjectConfig(
        name        = "cs_fyers",
        graphify_out = Path.home() / "Developer/cs_fyers/graphify-out",
        scope       = "project:cs_fyers",
    ),
    ProjectConfig(
        name        = "research",
        graphify_out = Path.home() / "Developer/research/graphify-out",
        scope       = "project:research",
    ),
]


# ── State helpers ──────────────────────────────────────────────────────────────

def load_state() -> dict:
    """Return {scope: mtime_float} for already-imported graphs."""
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ── graph.json parser — god nodes ─────────────────────────────────────────────

def extract_god_nodes(graph_json: Path, top_n: int = TOP_N_NODES) -> list[tuple[str, int]]:
    """
    Return [(label, total_degree)] for the top-N most-connected nodes.
    Deduplicates by label (summing degree for nodes sharing the same label).
    """
    try:
        with graph_json.open(encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        print(f"  WARNING: could not parse {graph_json.name}: {exc}", file=sys.stderr)
        return []

    nodes = data.get("nodes", [])
    links = data.get("links", data.get("edges", []))

    # id → label
    id_to_label: dict[str, str] = {}
    for n in nodes:
        nid   = n.get("id") or n.get("norm_label", "")
        label = n.get("label") or n.get("norm_label", nid)
        if nid:
            id_to_label[nid] = label

    # count raw degree per id
    raw_degree: Counter = Counter()
    for link in links:
        raw_degree[link.get("source", "")] += 1
        raw_degree[link.get("target", "")] += 1

    # aggregate by label (multiple nodes can share a label)
    label_degree: Counter = Counter()
    for nid, cnt in raw_degree.items():
        label = id_to_label.get(nid, nid)
        label_degree[label] += cnt

    return label_degree.most_common(top_n)


# ── GRAPH_REPORT.md parser — communities ──────────────────────────────────────

_COMMUNITY_RE = re.compile(r"\[\[_COMMUNITY_[^\|]*\|([^\]]+)\]\]")
_NAMED_RE     = re.compile(r"^- \[\[_COMMUNITY_")


def extract_communities(report_md: Path) -> list[str]:
    """
    Return the list of named (non-'Community N') communities from GRAPH_REPORT.md.
    """
    communities: list[str] = []
    try:
        in_hubs = False
        for line in report_md.read_text(encoding="utf-8", errors="replace").splitlines():
            if "Community Hubs" in line:
                in_hubs = True
                continue
            if in_hubs:
                # Stop at next ## section
                if line.startswith("## ") and "Community Hubs" not in line:
                    break
                m = _COMMUNITY_RE.search(line)
                if m:
                    name = m.group(1).strip()
                    # Skip unnamed communities ("Community 20", "Community 21", ...)
                    if not re.match(r"^Community \d+$", name):
                        communities.append(name)
    except Exception as exc:
        print(f"  WARNING: could not parse {report_md.name}: {exc}", file=sys.stderr)
    return communities


def extract_summary_stats(report_md: Path) -> str:
    """Extract the Summary line (nodes · edges · communities) from GRAPH_REPORT.md."""
    try:
        for line in report_md.read_text(encoding="utf-8", errors="replace").splitlines():
            if "nodes" in line and "edges" in line and "communities" in line:
                # Strip markdown list prefix if present
                return line.lstrip("- ").strip()
    except Exception:
        pass
    return ""


# ── Turn builders ──────────────────────────────────────────────────────────────

def build_turns(proj: ProjectConfig) -> list[dict]:
    """
    Build the two ingest turns for a project:
      Turn 1 — Architecture summary (stats + god nodes)
      Turn 2 — Community structure
    """
    graph_json  = proj.graphify_out / "graph.json"
    report_md   = proj.graphify_out / "GRAPH_REPORT.md"
    now_iso     = datetime.now(timezone.utc).isoformat()

    god_nodes   = extract_god_nodes(graph_json)
    communities = extract_communities(report_md)
    stats       = extract_summary_stats(report_md)

    # ── Turn 1: Architecture summary ──────────────────────────────────────────
    god_table_rows = "\n".join(
        f"  {label:<50} {deg} edges"
        for label, deg in god_nodes
    )
    arch_response = (
        f"Codebase: {proj.name}\n"
        f"Graph stats: {stats}\n\n"
        f"God nodes (most connected — start here for architecture questions):\n"
        f"{god_table_rows}"
    )

    turn_arch = {
        "prompt":     f"What is the high-level architecture and most-connected nodes of the {proj.name} codebase?",
        "response":   arch_response,
        "timestamp":  now_iso,
        "session_id": f"graphify-{proj.scope}-arch",
        "tags":       ["graphify", "codebase-structure", "god-nodes", proj.scope],
    }

    # ── Turn 2: Community structure ────────────────────────────────────────────
    if communities:
        comm_list = " · ".join(communities)
        comm_response = (
            f"Functional communities in {proj.name}:\n{comm_list}\n\n"
            f"Full details: graphify-out/GRAPH_REPORT.md"
        )
    else:
        comm_response = f"Community data not available for {proj.name}."

    turn_comm = {
        "prompt":     f"What are the major functional communities and topic areas in the {proj.name} codebase?",
        "response":   comm_response,
        "timestamp":  now_iso,
        "session_id": f"graphify-{proj.scope}-communities",
        "tags":       ["graphify", "codebase-structure", "communities", proj.scope],
    }

    return [turn_arch, turn_comm]


# ── Gateway POST ───────────────────────────────────────────────────────────────

def post_turns(
    client: httpx.Client,
    turns: list[dict],
    scope: str,
    gateway: str,
    dry_run: bool,
) -> bool:
    """POST turns to /ingest. Returns True on success."""
    if dry_run:
        return True
    try:
        resp = client.post(
            f"{gateway}/ingest",
            json={"source_app": "graphify", "scope": scope, "events": turns},
            timeout=30,
        )
        resp.raise_for_status()
        return True
    except httpx.HTTPStatusError as exc:
        print(f"  ERROR {exc.response.status_code}: {exc.response.text[:200]}", file=sys.stderr)
        return False
    except Exception as exc:
        print(f"  ERROR: {exc}", file=sys.stderr)
        return False


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        prog            = "import_graphify",
        description     = "Ingest graphify codebase graphs into the aimkgg memory gateway.",
        formatter_class = argparse.RawDescriptionHelpFormatter,
        epilog          = __doc__,
    )
    parser.add_argument(
        "--project", metavar="NAME",
        help="Only process this project (partial match on name, e.g. 'fyers_crk')",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show what would be ingested without sending anything",
    )
    parser.add_argument(
        "--reset", action="store_true",
        help="Ignore mtime state and re-ingest all projects",
    )
    parser.add_argument(
        "--gateway", default=GATEWAY_URL,
        help=f"Gateway base URL (default: {GATEWAY_URL})",
    )
    args = parser.parse_args()

    # ── Filter projects ────────────────────────────────────────────────────────
    projects = PROJECTS
    if args.project:
        projects = [p for p in PROJECTS if args.project in p.name]
        if not projects:
            print(f"ERROR: no project matching '{args.project}'", file=sys.stderr)
            print(f"Known projects: {[p.name for p in PROJECTS]}", file=sys.stderr)
            sys.exit(1)

    # ── Load state ─────────────────────────────────────────────────────────────
    if args.reset:
        state: dict = {}
        print("State reset — will re-ingest all projects.")
    else:
        state = load_state()

    if args.dry_run:
        print("DRY RUN — nothing will be sent to the gateway.\n")

    # ── Process each project ───────────────────────────────────────────────────
    with httpx.Client() as client:
        for proj in projects:
            report_md  = proj.graphify_out / "GRAPH_REPORT.md"
            graph_json = proj.graphify_out / "graph.json"

            print(f"── {proj.name}  [{proj.scope}]")

            if not proj.graphify_out.exists():
                print(f"   SKIP: graphify-out not found at {proj.graphify_out}")
                print()
                continue

            if not report_md.exists() or not graph_json.exists():
                print(f"   SKIP: missing GRAPH_REPORT.md or graph.json in {proj.graphify_out}")
                print()
                continue

            # Check mtime — skip if unchanged
            current_mtime = report_md.stat().st_mtime
            stored_mtime  = state.get(proj.scope)
            if not args.reset and stored_mtime and abs(current_mtime - stored_mtime) < 1.0:
                print(f"   UP TO DATE (last ingested: "
                      f"{datetime.fromtimestamp(stored_mtime).strftime('%Y-%m-%d %H:%M')})")
                print()
                continue

            # Build turns
            turns = build_turns(proj)

            # Preview
            for i, t in enumerate(turns, 1):
                print(f"   Turn {i}: {t['prompt']}")
                for line in t["response"].splitlines()[:6]:
                    print(f"           {line}")
                if len(t["response"].splitlines()) > 6:
                    print(f"           … (+{len(t['response'].splitlines()) - 6} lines)")
                print()

            # Post
            ok = post_turns(client, turns, proj.scope, args.gateway, args.dry_run)
            if ok:
                if not args.dry_run:
                    state[proj.scope] = current_mtime
                    save_state(state)
                    print(f"   ✓  Ingested {len(turns)} turns → extraction worker picks up in ~30s")
                else:
                    print(f"   ✓  (dry run) Would send {len(turns)} turns")
            else:
                print(f"   ✗  Failed to ingest — state NOT updated")

            if not args.dry_run:
                time.sleep(POLITE_DELAY)
            print()

    print("Done.")


if __name__ == "__main__":
    main()
