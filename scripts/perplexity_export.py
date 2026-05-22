#!/usr/bin/env python3
"""
perplexity_export.py
────────────────────
Export your full Perplexity conversation history directly via the internal API,
using your browser session cookie. No third-party tools, no limits, no auth dance.

How to get your cookie
──────────────────────
1. Open Chrome → perplexity.ai (while logged in)
2. DevTools (F12) → Network tab → filter Fetch/XHR
3. Click any API call (e.g. list_ask_threads)
4. Headers tab → Request Headers → find the 'cookie:' row
5. Copy the entire value (it's a long string starting with 'pplx.visitor-id=…')

You can also set it as an environment variable to avoid pasting each time:
  export PPLX_COOKIE='<paste full cookie string here>'

Usage
─────
  # Basic export (uses first_answer preview — fast, covers most single-turn threads)
  python scripts/perplexity_export.py --output ~/Downloads/pplx_export.json

  # Full export (fetches complete messages for multi-turn threads — slower)
  python scripts/perplexity_export.py --output ~/Downloads/pplx_export.json --fetch-full

  # Then import into the memory gateway:
  python scripts/import_transcripts.py \\
      --source perplexity-json \\
      --file ~/Downloads/pplx_export.json \\
      --scope global:work
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# curl_cffi impersonates Chrome's TLS fingerprint — required for Cloudflare-protected sites.
# httpx alone triggers a 403 because Cloudflare checks the TLS handshake.
try:
    from curl_cffi import requests as cf_requests
    _USE_CURL_CFFI = True
except ImportError:
    _USE_CURL_CFFI = False
    try:
        import httpx
    except ImportError:
        print("ERROR: install curl-cffi:  uv pip install curl-cffi", file=sys.stderr)
        sys.exit(1)

if not _USE_CURL_CFFI:
    print("WARNING: curl-cffi not installed — requests may be blocked by Cloudflare (403).")
    print("         Run: uv pip install curl-cffi")
    print()

# ── Constants ──────────────────────────────────────────────────────────────────

BASE_URL      = "https://www.perplexity.ai"
LIST_URL      = f"{BASE_URL}/rest/thread/list_ask_threads"
THREAD_URL    = f"{BASE_URL}/rest/thread"
API_VERSION   = "2.18"
PAGE_SIZE     = 20
POLITE_DELAY  = 0.3   # seconds between pagination requests
THREAD_DELAY  = 0.2   # seconds between individual thread fetches


# ── HTTP helpers ───────────────────────────────────────────────────────────────

def _headers(cookie: str) -> dict:
    return {
        "authority":        "www.perplexity.ai",
        "accept":           "*/*",
        "accept-language":  "en-IN,en-GB;q=0.9,en-US;q=0.8,en;q=0.7",
        "content-type":     "application/json",
        "cookie":           cookie,
        "origin":           "https://www.perplexity.ai",
        "referer":          "https://www.perplexity.ai/library",
        "sec-fetch-dest":   "empty",
        "sec-fetch-mode":   "cors",
        "sec-fetch-site":   "same-origin",
        "user-agent":       (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/148.0.0.0 Safari/537.36"
        ),
    }


# ── Thread list fetcher ────────────────────────────────────────────────────────

def fetch_all_threads(client, cookie: str) -> list[dict]:
    """
    Paginate through list_ask_threads and return every thread object.
    Handles the offset/has_next_page pagination pattern observed in the API.
    """
    hdrs    = _headers(cookie)
    threads = []
    offset  = 0
    total   = None

    while True:
        payload = {
            "limit":        PAGE_SIZE,
            "ascending":    False,
            "offset":       offset,
            "search_term":  "",
            "exclude_asi":  False,
            "include_assets": True,
        }
        resp = client.post(
            f"{LIST_URL}?version={API_VERSION}&source=default",
            json=payload,
            headers=hdrs,
            timeout=30,
        )

        if resp.status_code == 401:
            print("\nERROR: 401 Unauthorized — your cookie has expired.", file=sys.stderr)
            print("Refresh the cookie from DevTools and try again.", file=sys.stderr)
            sys.exit(1)

        resp.raise_for_status()
        batch = resp.json()

        # API returns a bare array
        if not isinstance(batch, list):
            batch = batch.get("threads", batch.get("results", []))

        if not batch:
            break

        threads.extend(batch)

        # total_threads is embedded in each item
        if total is None:
            total = batch[0].get("total_threads", 0)
            print(f"  Server reports {total} total threads.")

        print(f"  Fetched {len(threads)}/{total or '?'} …", end="\r", flush=True)

        has_next = any(t.get("has_next_page", False) for t in batch)
        if not has_next or (total and len(threads) >= total):
            break

        offset += PAGE_SIZE
        time.sleep(POLITE_DELAY)

    print()   # newline after \r progress
    return threads


# ── Full thread fetcher (multi-turn) ───────────────────────────────────────────

def fetch_thread_messages(client, cookie: str, uuid: str) -> list[dict]:
    """
    Fetch the full message list for a multi-turn thread.
    Returns [] on any error (caller falls back to first_answer).
    """
    try:
        resp = client.get(
            f"{THREAD_URL}/{uuid}?version={API_VERSION}&source=default",
            headers=_headers(cookie),
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else data.get("messages", [])
    except Exception:
        return []


# ── Turn extraction ────────────────────────────────────────────────────────────

def _parse_answer(raw: str | dict | None) -> str:
    """Extract plain answer text from the first_answer field (JSON string or dict)."""
    if not raw:
        return ""
    if isinstance(raw, dict):
        return raw.get("answer", "")
    try:
        return json.loads(raw).get("answer", "")
    except (json.JSONDecodeError, TypeError):
        return str(raw)


def thread_to_turns(thread: dict, messages: list[dict]) -> list[dict]:
    """
    Convert a thread object (+ optional full messages) into Turn dicts.
    Falls back gracefully to query_str / first_answer for single-turn threads.
    """
    session_id = thread.get("uuid", "")
    timestamp  = thread.get("last_query_datetime") or datetime.now(timezone.utc).isoformat()
    collection = thread.get("collection") or {}
    space      = collection.get("title", "")
    source     = thread.get("source", "perplexity")

    base_tags = ["batch-import", "perplexity-export"]
    if space:
        base_tags.append(f"space:{space}")
    if source:
        base_tags.append(f"src:{source}")

    turns: list[dict] = []

    # ── Multi-turn: use fetched messages ───────────────────────────────────────
    if messages:
        i = 0
        while i < len(messages):
            msg  = messages[i]
            role = (msg.get("role") or "").lower()

            if role in ("user", "human"):
                query = (msg.get("content") or msg.get("query") or "").strip()
                j = i + 1
                while j < len(messages) and (messages[j].get("role") or "").lower() not in ("assistant", "ai"):
                    j += 1
                if j < len(messages):
                    ans_msg = messages[j]
                    answer  = (
                        ans_msg.get("content")
                        or ans_msg.get("answer")
                        or _parse_answer(ans_msg.get("text"))
                    ).strip()
                    if query and answer:
                        turns.append({
                            "prompt":     query,
                            "response":   answer,
                            "timestamp":  msg.get("created_at", timestamp),
                            "session_id": session_id,
                            "tags":       base_tags,
                        })
                    i = j + 1
                else:
                    i += 1
            else:
                i += 1

    # ── Single-turn fallback: use thread-level metadata ────────────────────────
    if not turns:
        query  = (thread.get("query_str") or "").strip()
        answer = _parse_answer(thread.get("first_answer")).strip()

        if query and answer:
            turns.append({
                "prompt":     query,
                "response":   answer,
                "timestamp":  timestamp,
                "session_id": session_id,
                "tags":       base_tags,
            })

    return turns


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        prog            = "perplexity_export",
        description     = "Export Perplexity history to JSON for import into aimkgg.",
        formatter_class = argparse.RawDescriptionHelpFormatter,
        epilog          = __doc__,
    )
    parser.add_argument(
        "--output", type=Path, required=True,
        help="Output JSON file (e.g. ~/Downloads/pplx_export.json)",
    )
    parser.add_argument(
        "--cookie", type=str, default="",
        help="Full cookie header string (or set env PPLX_COOKIE)",
    )
    parser.add_argument(
        "--fetch-full", action="store_true",
        help="Fetch complete messages for multi-turn threads (slower, more complete)",
    )
    args = parser.parse_args()

    # ── Resolve cookie ─────────────────────────────────────────────────────────
    cookie = args.cookie.strip() or os.environ.get("PPLX_COOKIE", "").strip()
    if not cookie:
        print("Paste your Perplexity cookie string (copied from DevTools → Headers → cookie:)")
        print("Input is hidden — paste and press Enter.")
        cookie = getpass.getpass("Cookie: ").strip()

    if not cookie:
        print("ERROR: No cookie provided.", file=sys.stderr)
        sys.exit(1)

    output_path = args.output.expanduser()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # curl_cffi impersonates Chrome's TLS fingerprint, bypassing Cloudflare's bot check.
    # httpx alone triggers 403 because Cloudflare inspects the TLS handshake.
    if _USE_CURL_CFFI:
        client_ctx = cf_requests.Session(impersonate="chrome")
    else:
        import httpx
        client_ctx = httpx.Client(follow_redirects=True)

    with client_ctx as client:

        # ── Verify auth ────────────────────────────────────────────────────────
        print("Verifying authentication…")
        try:
            check = client.get(
                f"{BASE_URL}/rest/thread/session?version={API_VERSION}&source=default",
                headers=_headers(cookie),
                timeout=10,
            )
            if check.status_code == 401:
                print("ERROR: 401 — cookie is invalid or expired.", file=sys.stderr)
                sys.exit(1)
            if check.status_code == 403:
                print("ERROR: 403 — Cloudflare blocked the request.", file=sys.stderr)
                print("       Install curl-cffi:  uv pip install curl-cffi", file=sys.stderr)
                sys.exit(1)
        except Exception:
            pass  # non-fatal; list call will surface the real error

        # ── Fetch thread list ──────────────────────────────────────────────────
        print("Fetching thread list from Perplexity…")
        threads = fetch_all_threads(client, cookie)
        print(f"Fetched {len(threads)} threads.")

        # ── Extract turns ──────────────────────────────────────────────────────
        all_turns: list[dict] = []
        multi_turn_count = sum(1 for t in threads if (t.get("query_count") or 1) > 1)

        if args.fetch_full and multi_turn_count:
            print(f"Fetching full messages for {multi_turn_count} multi-turn thread(s)…")

        for idx, thread in enumerate(threads, 1):
            uuid        = thread.get("uuid", "")
            query_count = thread.get("query_count") or 1
            messages: list[dict] = []

            if args.fetch_full and query_count > 1:
                print(f"  [{idx}/{len(threads)}] {uuid[:8]}… ({query_count} turns)", end="\r")
                messages = fetch_thread_messages(client, cookie, uuid)
                time.sleep(THREAD_DELAY)

            turns = thread_to_turns(thread, messages)
            all_turns.extend(turns)

        if args.fetch_full and multi_turn_count:
            print()

        # ── Save ───────────────────────────────────────────────────────────────
        export = {
            "source":        "perplexity",
            "exported_at":   datetime.now(timezone.utc).isoformat(),
            "total_threads": len(threads),
            "total_turns":   len(all_turns),
            "turns":         all_turns,
        }
        output_path.write_text(json.dumps(export, indent=2, ensure_ascii=False), encoding="utf-8")

        print()
        print(f"✓  Exported {len(all_turns)} turns from {len(threads)} threads")
        print(f"   Saved to: {output_path}")
        print()
        print("Next — import into the memory gateway:")
        print(f"  python scripts/import_transcripts.py \\")
        print(f"      --source perplexity-json \\")
        print(f"      --file {output_path} \\")
        print(f"      --scope global:work")


if __name__ == "__main__":
    main()
