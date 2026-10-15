#!/usr/bin/env python3
"""
fetch_perplexity_cookie.py
──────────────────────────
Extract the Perplexity session cookie from any supported browser, verify it
against the thread-list API, and write PPLX_COOKIE into the project .env.

Supported browsers (tried in order):
  Perplexity app (native macOS), Comet, Chrome, Brave, Edge, Chromium, Firefox, Opera, Vivaldi
  + manual paste fallback

Requirements
────────────
  uv pip install browser-cookie3 curl-cffi cryptography

Usage
─────
  python scripts/fetch_perplexity_cookie.py              # auto-detect
  python scripts/fetch_perplexity_cookie.py --browser comet
  python scripts/fetch_perplexity_cookie.py --print-only
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import browser_cookie3
except ImportError:
    sys.exit("ERROR: browser-cookie3 not installed.\n       Run:  uv pip install browser-cookie3")

try:
    from curl_cffi import requests as cf_req
    _HAS_CURL = True
except ImportError:
    _HAS_CURL = False

DOMAIN   = "perplexity.ai"
ENV_KEY  = "PPLX_COOKIE"
LIST_URL = "https://www.perplexity.ai/rest/thread/list_ask_threads?version=2.18&source=default"

PRIORITY_NAMES = [
    "__Secure-next-auth.session-token",
    "__Secure-next-auth.callback-url",
    "pplx.visitor-id",
    "pplx-user-locale",
    "next-auth.csrf-token",
]


# ── Chromium custom-app cookie reader ─────────────────────────────────────────

def _keychain_password(service: str) -> bytes:
    """Fetch the AES password from macOS Keychain for a Chromium-based app."""
    result = subprocess.run(
        ["security", "find-generic-password", "-s", service, "-w"],
        capture_output=True, text=True,
    )
    pw = result.stdout.strip()
    if not pw:
        raise RuntimeError(f"Keychain entry '{service}' not found")
    return pw.encode("utf-8")


def _derive_key(password: bytes) -> bytes:
    """Derive 128-bit AES key the same way Chromium does on macOS."""
    return hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1003, dklen=16)


def _decrypt_cookie_value(encrypted: bytes, key: bytes) -> str:
    """Decrypt a v10/v11 Chromium cookie value."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.backends import default_backend
    except ImportError:
        sys.exit("ERROR: cryptography not installed.\n       Run:  uv pip install cryptography")

    if encrypted[:3] in (b"v10", b"v11"):
        encrypted = encrypted[3:]
    iv = b" " * 16
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
    dec = cipher.decryptor()
    raw = dec.update(encrypted) + dec.finalize()
    pad = raw[-1]  # PKCS7 padding length
    return raw[:-pad].decode("utf-8", errors="replace")


def load_chromium_app_cookies(cookie_db: Path, keychain_service: str) -> dict[str, str]:
    """
    Read perplexity.ai cookies from any Chromium-based app's cookie database.
    Works for Comet, Perplexity desktop app, or any Electron app.
    """
    if not cookie_db.exists():
        raise FileNotFoundError(f"Cookie DB not found: {cookie_db}")

    password = _keychain_password(keychain_service)
    key      = _derive_key(password)

    # Copy DB — browser may have it locked
    with tempfile.NamedTemporaryFile(suffix=".cookies.db", delete=False) as tmp:
        shutil.copy2(cookie_db, tmp.name)
        tmp_path = tmp.name

    cookies: dict[str, str] = {}
    try:
        conn = sqlite3.connect(tmp_path)
        conn.row_factory = sqlite3.Row
        cur  = conn.execute(
            "SELECT name, value, encrypted_value, host_key FROM cookies "
            "WHERE host_key LIKE ?",
            (f"%{DOMAIN}%",),
        )
        for row in cur:
            name = row["name"]
            val  = row["value"]
            enc  = row["encrypted_value"]
            if not val and enc:
                try:
                    val = _decrypt_cookie_value(enc, key)
                except Exception:
                    val = ""
            if val:
                cookies[name] = val
        conn.close()
    finally:
        Path(tmp_path).unlink(missing_ok=True)

    return cookies


# ── Apple .binarycookies parser (WebKit / sandboxed Mac apps) ─────────────────

def load_binarycookies(cookie_file: Path) -> dict[str, str]:
    """
    Parse an Apple .binarycookies file (used by sandboxed macOS apps that
    embed WKWebView, including the Perplexity native app).
    No decryption needed — values are stored in plaintext.
    """
    data = cookie_file.read_bytes()
    if data[:4] != b"cook":
        raise ValueError(f"Not a valid .binarycookies file: {cookie_file}")

    num_pages = struct.unpack_from(">I", data, 4)[0]
    page_sizes = [struct.unpack_from(">I", data, 8 + i * 4)[0] for i in range(num_pages)]

    offset = 8 + num_pages * 4
    cookies: dict[str, str] = {}

    for page_size in page_sizes:
        page = data[offset: offset + page_size]
        offset += page_size

        num_cookies = struct.unpack_from("<I", page, 4)[0]
        cookie_offsets = [struct.unpack_from("<I", page, 8 + i * 4)[0] for i in range(num_cookies)]

        for co in cookie_offsets:
            # Cookie record header (little-endian)
            # 0: size, 4: flags, 8: port?, 12: domain_off, 16: name_off,
            # 20: path_off, 24: value_off, 28: comment_off, 32: comment_url_off
            # 36: expiry (f64), 44: creation (f64)
            try:
                domain_off = struct.unpack_from("<I", page, co + 12)[0]
                name_off   = struct.unpack_from("<I", page, co + 16)[0]
                value_off  = struct.unpack_from("<I", page, co + 24)[0]

                def _cstr(base_off: int) -> str:
                    end = page.index(b"\x00", co + base_off)
                    return page[co + base_off: end].decode("utf-8", errors="replace")

                domain = _cstr(domain_off)
                name   = _cstr(name_off)
                value  = _cstr(value_off)

                if DOMAIN in domain and name and value:
                    cookies[name] = value
            except Exception:
                continue

    return cookies


def load_perplexity_app_cookies() -> dict[str, str]:
    """Load cookies from the sandboxed Perplexity macOS app."""
    candidates = [
        Path.home() / "Library/Containers/ai.perplexity.mac/Data/Library/Cookies/Cookies.binarycookies",
    ]
    for path in candidates:
        if path.exists():
            return load_binarycookies(path)
    raise FileNotFoundError("Perplexity app cookie file not found")


# ── Standard browser loaders via browser_cookie3 ──────────────────────────────

def _bc3_loader(fn):
    """Wrap a browser_cookie3 loader to return a dict of perplexity.ai cookies."""
    def load() -> dict[str, str]:
        jar = fn(domain_name=DOMAIN)
        return {c.name: c.value for c in jar}
    return load


BROWSER_LOADERS: dict[str, callable] = {
    # Perplexity native app first — that's where conversation history lives
    "perplexity_app": load_perplexity_app_cookies,
    # Comet second
    "comet": lambda: load_chromium_app_cookies(
        Path.home() / "Library/Application Support/Comet/Default/Cookies",
        "Comet Safe Storage",
    ),
    "chrome":   _bc3_loader(browser_cookie3.chrome),
    "brave":    _bc3_loader(browser_cookie3.brave),
    "edge":     _bc3_loader(browser_cookie3.edge),
    "chromium": _bc3_loader(browser_cookie3.chromium),
    "firefox":  _bc3_loader(browser_cookie3.firefox),
    "opera":    _bc3_loader(getattr(browser_cookie3, "opera", lambda **_: [])),
    "vivaldi":  _bc3_loader(getattr(browser_cookie3, "vivaldi", lambda **_: [])),
}


# ── Cookie header builder ──────────────────────────────────────────────────────

def build_cookie_header(cookies: dict[str, str]) -> str:
    ordered, seen = [], set()
    for name in PRIORITY_NAMES:
        if name in cookies:
            ordered.append((name, cookies[name]))
            seen.add(name)
    for name in sorted(cookies):
        if name not in seen:
            ordered.append((name, cookies[name]))
    return "; ".join(f"{n}={v}" for n, v in ordered)


def has_session_token(cookies: dict) -> bool:
    return any("session-token" in k for k in cookies)


# ── API verification ───────────────────────────────────────────────────────────

def verify_has_threads(cookie_str: str) -> bool:
    headers = {
        "cookie":       cookie_str,
        "content-type": "application/json",
        "user-agent":   "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
        "origin":       "https://www.perplexity.ai",
        "referer":      "https://www.perplexity.ai/library",
    }
    payload = {"limit": 1, "ascending": False, "offset": 0, "search_term": "", "exclude_asi": False, "include_assets": False}
    try:
        if _HAS_CURL:
            with cf_req.Session(impersonate="chrome") as s:
                r = s.post(LIST_URL, json=payload, headers=headers, timeout=10)
                return r.status_code == 200 and isinstance(r.json(), list) and len(r.json()) > 0
    except Exception:
        pass
    return False


# ── .env writer ────────────────────────────────────────────────────────────────

def update_env_file(env_path: Path, cookie: str) -> None:
    env_path = env_path.resolve()
    existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    pattern  = re.compile(rf"^{re.escape(ENV_KEY)}=.*$", re.MULTILINE)
    new_line = f"{ENV_KEY}='{cookie}'"
    if pattern.search(existing):
        updated = pattern.sub(new_line, existing)
    else:
        sep     = "\n# ── Perplexity ────────────────────────────────────────────────────────────────\n"
        updated = existing.rstrip("\n") + sep + new_line + "\n"
    env_path.write_text(updated, encoding="utf-8")
    print(f"✓  {ENV_KEY} written to {env_path}")


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    project_root = Path(__file__).resolve().parent.parent
    default_env  = project_root / ".env"

    parser = argparse.ArgumentParser(description="Extract Perplexity cookie from any browser and write to .env")
    parser.add_argument("--env",        type=Path, default=default_env, metavar="PATH")
    parser.add_argument("--print-only", action="store_true")
    parser.add_argument("--browser",    type=str,  default="",
                        help=f"Force a specific browser: {', '.join(BROWSER_LOADERS)}")
    args = parser.parse_args()

    # ── Build candidate list ───────────────────────────────────────────────────
    if args.browser:
        name = args.browser.lower()
        if name not in BROWSER_LOADERS:
            sys.exit(f"Unknown browser '{name}'. Choices: {', '.join(BROWSER_LOADERS)}")
        candidates = [(name, BROWSER_LOADERS[name])]
    else:
        candidates = list(BROWSER_LOADERS.items())

    # ── Try each browser ───────────────────────────────────────────────────────
    found: list[tuple[str, dict]] = []

    print(f"Scanning browsers for {DOMAIN} cookies…")
    for name, loader in candidates:
        try:
            cookies = loader()
            if not cookies:
                print(f"  {name:12s}  (no {DOMAIN} cookies)")
                continue
            has_tok = has_session_token(cookies)
            print(f"  {name:12s}  {len(cookies)} cookies  session-token: {'yes' if has_tok else 'NO'}")
            if has_tok:
                found.append((name, cookies))
        except FileNotFoundError:
            print(f"  {name:12s}  (not installed)")
        except Exception as e:
            print(f"  {name:12s}  (error: {e})")

    # ── Verify which one has threads ───────────────────────────────────────────
    working: tuple[str, dict] | None = None

    if found:
        print("\nVerifying which session has conversation history…")
        for bname, cookies in found:
            cookie_str = build_cookie_header(cookies)
            ok = verify_has_threads(cookie_str)
            print(f"  {bname:12s}  {'✓ has threads' if ok else '✗ 0 threads'}")
            if ok and working is None:
                working = (bname, cookies)

    # ── Manual fallback ────────────────────────────────────────────────────────
    if working is None:
        print("\nNo browser returned threads automatically.")
        print("Copy your cookie to the clipboard, then press Enter:")
        print("  Comet → perplexity.ai → right-click → Inspect → Network → any request → Headers → cookie:")
        print("  (pasting a long cookie directly into this prompt will silently truncate —")
        print("   macOS terminals cap a canonical-mode input line at ~1024 bytes. This reads")
        print("   your clipboard via `pbpaste` instead, which has no such limit.)")
        print()
        manual = ""
        try:
            input("Press Enter once the cookie is copied to your clipboard...")
            clip = subprocess.run(
                ["pbpaste"], capture_output=True, text=True, timeout=5
            ).stdout.strip()
            if clip and "=" in clip:
                manual = clip
                print(f"  Read {len(manual)} chars from clipboard.")
            else:
                print("  Clipboard didn't look like a cookie string.")
        except (EOFError, KeyboardInterrupt):
            manual = ""
        except (subprocess.SubprocessError, FileNotFoundError):
            print("  pbpaste unavailable — falling back to manual hidden paste (may truncate).")
            try:
                import getpass
                manual = getpass.getpass("Cookie (hidden): ").strip()
            except (EOFError, KeyboardInterrupt):
                manual = ""
        if not manual:
            sys.exit("No cookie provided — aborting.")
        # Use first found session-token browser as name, or "manual"
        bname = found[0][0] if found else "manual"
        working = (bname, {k: v for part in manual.split(";") if "=" in part for k, v in [part.strip().split("=", 1)]})

    bname, cookies = working
    cookie_str = build_cookie_header(cookies)
    print(f"\nUsing: {bname}  ({len(cookies)} cookies, {len(cookie_str)} chars)")

    if args.print_only:
        print(f"\n{ENV_KEY}='{cookie_str}'")
        return

    update_env_file(args.env, cookie_str)


if __name__ == "__main__":
    main()
