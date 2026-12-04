"""Acceptance tests: snippet search embeds each stored text only once."""

import asyncio
import sqlite3

import pytest

from apps.retriever import transcript_search as t


class FakeEmbed:
    def __init__(self):
        self.calls = []
        self.fail_on = None      # fail any batch containing this text
        self.hang_on = None      # hang on any batch containing this text

    async def __call__(self, texts, client):
        texts = list(texts)
        self.calls.append(texts)
        if self.fail_on in texts:
            return None
        if self.hang_on in texts:
            await asyncio.sleep(30)
        return [[1.0, 0.0] if ("match" in x or x.startswith("q")) else [0.0, 1.0] for x in texts]

    def embedded(self, prefix="doc"):
        return [x for call in self.calls for x in call if x.startswith(prefix)]


@pytest.fixture
def embed(monkeypatch):
    fake = FakeEmbed()
    monkeypatch.setattr(t, "_embed_batch", fake)
    return fake


def make_db(tmp_path, rows):
    path = str(tmp_path / "t.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, timestamp TEXT, "
                 "scope TEXT, request_type TEXT, prompt TEXT, response TEXT, event_summary TEXT)")
    conn.executemany("INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?)",
                     [(i, f"{n:06d}", "global:work", None, "p", resp, summ)
                      for n, (i, resp, summ) in enumerate(rows)])
    conn.commit()
    conn.close()
    return path


def rows(n):
    return [(f"e{i}", f"doc {i}" + (" match" if i == 3 else ""), None) for i in range(n)]


def run(ts, query="q1"):
    return asyncio.run(ts.search(query, scope="global:work"))


def test_second_search_embeds_only_the_query(tmp_path, embed):
    ts = t.TranscriptSearch(make_db(tmp_path, rows(10)))
    assert run(ts, "q1") == ["doc 3 match"]
    embed.calls.clear()
    assert run(ts, "q2") == ["doc 3 match"]
    assert embed.calls == [["q2"]]


def test_only_new_or_changed_text_is_embedded(tmp_path, embed):
    ts = t.TranscriptSearch(make_db(tmp_path, rows(5)))
    run(ts)
    embed.calls.clear()
    make_db(tmp_path, rows(6))
    run(ts)
    assert embed.embedded() == ["doc 5"]
    embed.calls.clear()
    make_db(tmp_path, [("e0", "doc 0", "doc summary match")])
    assert "doc summary match" in run(ts)
    assert embed.embedded() == ["doc summary match"]


def test_duplicate_texts_embedded_once(tmp_path, embed):
    ts = t.TranscriptSearch(make_db(tmp_path, [("a", "doc same", None), ("b", "doc same", None)]))
    run(ts)
    assert embed.embedded() == ["doc same"]


def test_corpus_is_embedded_in_small_batches(tmp_path, embed):
    ts = t.TranscriptSearch(make_db(tmp_path, rows(40)))
    run(ts)
    assert max(len(c) for c in embed.calls) <= t._EMBED_BATCH_SIZE <= 32
    assert sorted(embed.embedded()) == sorted(r[1] for r in rows(40))


def test_cancelled_search_keeps_finished_batches(tmp_path, embed, monkeypatch):
    monkeypatch.setattr(t, "_EMBED_BATCH_SIZE", 4)
    ts = t.TranscriptSearch(make_db(tmp_path, rows(12)))
    embed.hang_on = "doc 0"          # newest first, so this is in the last batch

    async def cancelled():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ts.search("q1", scope="global:work"), 0.3)

    asyncio.run(cancelled())
    embed.hang_on = None
    embed.calls.clear()
    assert run(ts) == ["doc 3 match"]
    assert len(embed.embedded()) == 4


def test_failed_batch_falls_back_and_is_not_cached(tmp_path, embed, monkeypatch):
    monkeypatch.setattr(t, "_EMBED_BATCH_SIZE", 4)
    ts = t.TranscriptSearch(make_db(tmp_path, rows(12)))
    monkeypatch.setattr(ts, "_fallback_search", lambda *a: ["fallback"])
    embed.fail_on = "doc 0"
    assert run(ts) == ["fallback"]
    embed.fail_on = None
    embed.calls.clear()
    assert run(ts) == ["doc 3 match"]
    assert len(embed.embedded()) == 4


def test_cache_is_bounded(tmp_path, embed, monkeypatch):
    assert t._EMBED_CACHE_MAX >= t._CORPUS_LIMIT
    monkeypatch.setattr(t, "_EMBED_CACHE_MAX", 5)
    ts = t.TranscriptSearch(make_db(tmp_path, rows(12)))
    assert run(ts) == ["doc 3 match"]     # a corpus larger than the cache still ranks fully
    assert len(ts._embed_cache) <= 5
