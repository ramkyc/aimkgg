"""Acceptance tests: each of the four retrieval searches has its own time limit."""

import asyncio
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from apps.gateway import router as r

NAMES = ("facts", "nodes", "episodes", "snippets")


class Fake:
    """Stands in for both the graph client and the transcript search."""

    def __init__(self, delays=None, fail=()):
        self.delays = delays or {}
        self.fail = set(fail)
        self.cancelled = set()

    async def _run(self, name, result):
        if name in self.fail:
            raise RuntimeError("boom")
        try:
            await asyncio.sleep(self.delays.get(name, 0))
        except asyncio.CancelledError:
            self.cancelled.add(name)
            raise
        return result

    async def search_facts(self, *a, **k):
        return await self._run("facts", [{"fact_id": "f1", "claim": "c"}])

    async def search_nodes(self, *a, **k):
        return await self._run("nodes", [])

    async def get_episodes(self, *a, **k):
        return await self._run("episodes", [{"episode_id": "e1", "summary": "s", "group_id": "g"}])

    async def search(self, *a, **k):
        return await self._run("snippets", ["snip"])


def retrieve(fake):
    t0 = time.monotonic()
    packet = asyncio.run(r._retrieve_context(fake, fake, "q", ["global:work"], "global:work"))
    return packet, time.monotonic() - t0


def set_limits(monkeypatch, **limits):
    for name in NAMES:
        monkeypatch.setitem(r.SEARCH_TIMEOUTS_S, name, limits.get(name, 5.0))


def warnings_of(caplog):
    return " ".join(x.getMessage() for x in caplog.records if x.levelno == logging.WARNING)


def test_slow_search_is_dropped_and_others_returned(monkeypatch, caplog):
    set_limits(monkeypatch, facts=0.2)
    fake = Fake(delays={"facts": 30})
    packet, elapsed = retrieve(fake)
    assert elapsed < 2
    assert packet.facts == []
    assert [e.episode_id for e in packet.episodes] == ["e1"]
    assert packet.snippets == ["snip"]
    assert fake.cancelled == {"facts"}
    assert "facts" in warnings_of(caplog)


def test_limits_run_in_parallel(monkeypatch):
    set_limits(monkeypatch, **{n: 0.4 for n in NAMES})
    packet, elapsed = retrieve(Fake(delays={n: 30 for n in NAMES}))
    assert elapsed < 1.2
    assert (packet.facts, packet.nodes, packet.episodes, packet.snippets) == ([], [], [], [])


def test_each_search_has_its_own_limit(monkeypatch):
    set_limits(monkeypatch, facts=0.1, snippets=2.0)
    packet, _ = retrieve(Fake(delays={"facts": 0.5, "snippets": 0.5}))
    assert packet.facts == []
    assert packet.snippets == ["snip"]


def test_failing_search_is_logged_by_name(monkeypatch, caplog):
    set_limits(monkeypatch)
    packet, _ = retrieve(Fake(fail={"nodes"}))
    assert [f.fact_id for f in packet.facts] == ["f1"]
    assert "nodes" in warnings_of(caplog)


def test_each_search_duration_is_logged(monkeypatch, caplog):
    set_limits(monkeypatch)
    caplog.set_level(logging.INFO, logger=r.logger.name)
    retrieve(Fake())
    lines = [x.getMessage() for x in caplog.records if x.levelno == logging.INFO]
    assert any(all(n in line for n in NAMES) and "ms" in line for line in lines)


def test_limit_comes_from_environment():
    code = "from apps.gateway import router as r; print(sorted(r.SEARCH_TIMEOUTS_S.items()))"
    root = Path(__file__).parents[1]
    for value, expected in ((None, 20.0), ("7", 7.0)):
        env = {k: v for k, v in os.environ.items() if k != "RETRIEVAL_TIMEOUT_S"}
        if value:
            env["RETRIEVAL_TIMEOUT_S"] = value
        out = subprocess.run([sys.executable, "-c", code], cwd=root, env=env,
                             capture_output=True, text=True, check=True).stdout.strip()
        assert out == str(sorted((n, expected) for n in NAMES))
