#!/usr/bin/env python3
"""
scripts/execute_graph_cleanup.py
──────────────────────────────────
Phase 2 (graph pollution) — actual deletion step. DESTRUCTIVE.

Consumes data/graph_cleanup_plan.json (built by build_graph_cleanup_plan.py)
and calls graphiti_core.Graphiti.remove_episode(uuid) for every uuid in the
selected category/categories. remove_episode() safely removes the episode
plus only the edges/entity-nodes exclusively owned by it, preserving
anything shared with other kept episodes.

Safety:
  - Defaults to --dry-run (prints what it would do, deletes nothing).
  - Requires --execute to actually perform deletions.
  - Bounded concurrency via asyncio.Semaphore (default 8) — remove_episode
    does several sequential Neo4j round-trips internally, so modest
    concurrency matters for throughput on ~20k deletions.
  - Writes a checkpoint file (uuids successfully deleted) after every batch
    so a re-run with --resume skips already-deleted uuids. Safe to
    interrupt (Ctrl-C) and resume later.
  - --limit N caps how many uuids are processed, for benchmarking timing
    on a small batch before committing to the full run.

Usage:
    # Benchmark on 20 noise episodes, no deletion:
    python scripts/execute_graph_cleanup.py --category noise --limit 20

    # Benchmark on 20 noise episodes, WITH deletion:
    python scripts/execute_graph_cleanup.py --category noise --limit 20 --execute

    # Full run:
    python scripts/execute_graph_cleanup.py --category both --execute
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("execute-graph-cleanup")
logging.getLogger("neo4j").setLevel(logging.WARNING)
logging.getLogger("graphiti_core").setLevel(logging.WARNING)


def _load_env(env_path: Path) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k, v.strip().strip("'").strip('"'))


def _load_plan(path: Path) -> dict:
    return json.loads(path.read_text())


def _load_checkpoint(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return set(json.loads(path.read_text()))


def _save_checkpoint(path: Path, done: set[str]) -> None:
    path.write_text(json.dumps(sorted(done)))


async def _delete_one(graphiti, uuid: str, sem: asyncio.Semaphore) -> tuple[str, bool, str | None]:
    async with sem:
        try:
            await graphiti.remove_episode(uuid)
            return uuid, True, None
        except Exception as exc:
            return uuid, False, f"{type(exc).__name__}: {exc}"


async def run(args: argparse.Namespace) -> None:
    _load_env(Path(args.env))

    from apps.retriever.graph_client import GraphClient

    plan = _load_plan(Path(args.plan))

    targets: list[dict] = []
    if args.category in ("noise", "both"):
        targets.extend(plan["delete_noise"])
    if args.category in ("duplicate", "both"):
        targets.extend(plan["delete_duplicate"])

    uuids = [t["uuid"] for t in targets]
    logger.info("Plan category=%s -> %d candidate uuids", args.category, len(uuids))

    checkpoint_path = Path(args.checkpoint)
    done: set[str] = _load_checkpoint(checkpoint_path) if args.resume else set()
    if done:
        logger.info("Resuming: %d uuids already marked done in checkpoint", len(done))

    remaining = [u for u in uuids if u not in done]
    if args.limit:
        remaining = remaining[: args.limit]
    logger.info("Uuids to process this run: %d", len(remaining))

    if not remaining:
        logger.info("Nothing to do.")
        return

    if not args.execute:
        logger.info("[DRY RUN] Would delete %d episodes. No changes made. Pass --execute to actually delete.", len(remaining))
        logger.info("Sample uuids: %s", remaining[:5])
        return

    client = GraphClient()
    await client.connect()
    graphiti = client._graphiti  # noqa: SLF001 — script-internal use only

    sem = asyncio.Semaphore(args.concurrency)
    ok_count = 0
    fail_count = 0
    failures: list[tuple[str, str]] = []
    start = time.monotonic()

    batch_size = args.batch_size
    for i in range(0, len(remaining), batch_size):
        batch = remaining[i : i + batch_size]
        results = await asyncio.gather(*(_delete_one(graphiti, u, sem) for u in batch))
        for uuid, success, err in results:
            if success:
                ok_count += 1
                done.add(uuid)
            else:
                fail_count += 1
                failures.append((uuid, err or "unknown error"))
        _save_checkpoint(checkpoint_path, done)
        elapsed = time.monotonic() - start
        processed = i + len(batch)
        rate = processed / elapsed if elapsed > 0 else 0
        logger.info(
            "  %d / %d  (ok=%d fail=%d)  %.2fs elapsed  %.2f/s  est. remaining: %.1fs",
            processed, len(remaining), ok_count, fail_count, elapsed, rate,
            (len(remaining) - processed) / rate if rate > 0 else float("inf"),
        )

    await client.close()

    total_elapsed = time.monotonic() - start
    logger.info(
        "Done. ok=%d fail=%d in %.2fs (%.3fs/episode avg)",
        ok_count, fail_count, total_elapsed,
        total_elapsed / len(remaining) if remaining else 0,
    )
    if failures:
        logger.warning("First 10 failures:")
        for uuid, err in failures[:10]:
            logger.warning("  %s: %s", uuid, err)


def main() -> None:
    parser = argparse.ArgumentParser(description="Execute graph cleanup plan (destructive; dry-run by default).")
    parser.add_argument("--env", default=".env")
    parser.add_argument("--plan", default="data/graph_cleanup_plan.json")
    parser.add_argument("--category", choices=["noise", "duplicate", "both"], default="both")
    parser.add_argument("--limit", type=int, default=0, help="Cap number of uuids processed (0 = no cap)")
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=50, help="Uuids per checkpoint-save batch")
    parser.add_argument("--checkpoint", default="data/graph_cleanup_checkpoint.json")
    parser.add_argument("--resume", action="store_true", help="Skip uuids already in the checkpoint file")
    parser.add_argument("--execute", action="store_true", help="Actually perform deletions (default is dry-run)")
    args = parser.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
