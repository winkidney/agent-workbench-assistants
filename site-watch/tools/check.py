#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Check the sites in config.toml; print only what changed.

For each site: the HTTP status (and optionally text on the page), and for
https how many days its certificate has left. A site that goes down, comes
back, or whose certificate enters the warning window is printed once; a
routine with notify_on_output turns that into a notification. Nothing new:
nothing printed. State is kept in raw/sites/state.json next to the config.

  uv run tools/check.py                   check, print changes, save state
  uv run tools/check.py --status          print every site now (state untouched)
  uv run tools/check.py --config FILE     use another config (state beside it)

Exit status 2 with a message on stderr when the config is invalid.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import socket
import ssl
import sys
import time
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config.toml"
WORKERS = 8  # sites checked at once, so hanging sites cost one timeout, not one each
RETRY_PAUSE = 5  # seconds before checking a failed site again
SITE_KEYS = {"url", "expect", "contains", "tls_days"}


class ConfigError(Exception):
    pass


def load_config(path: Path = CONFIG) -> dict:
    """The config with each site checked and defaults filled in."""
    try:
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"{path}: not found")
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}")

    timeout = cfg.get("timeout", 15)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ConfigError(f"{path}: timeout must be a positive number of seconds")
    raw_sites = cfg.get("sites", [])
    if not isinstance(raw_sites, list):
        raise ConfigError(f"{path}: sites must be written as [[sites]] tables")

    sites, seen = [], set()
    for n, s in enumerate(raw_sites, 1):
        where = f"{path}: [[sites]] #{n}"
        if not isinstance(s, dict):
            raise ConfigError(f"{where}: must be a table with url = \"...\"")
        unknown = set(s) - SITE_KEYS
        if unknown:
            raise ConfigError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}; "
                              f"allowed: {', '.join(sorted(SITE_KEYS))}")
        url = s.get("url")
        if not isinstance(url, str) or not url:
            raise ConfigError(f"{where}: url is missing")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ConfigError(f"{where}: url {url!r} must start with http:// or https://")
        if url in seen:
            raise ConfigError(f"{where}: {url} is listed twice")
        seen.add(url)
        expect = s.get("expect", 200)
        if type(expect) is not int or not 100 <= expect <= 599:
            raise ConfigError(f"{where} ({url}): expect must be an HTTP status such as 200")
        contains = s.get("contains")
        if contains is not None and (not isinstance(contains, str) or not contains):
            raise ConfigError(f"{where} ({url}): contains must be non-empty text")
        tls_days = s.get("tls_days", 14)
        if type(tls_days) is not int or tls_days < 0:
            raise ConfigError(f"{where} ({url}): tls_days must be a whole number of days")
        sites.append({"url": url, "expect": expect, "contains": contains, "tls_days": tls_days})
    return {"sites": sites, "timeout": float(timeout)}


def cert_days(host: str, port: int, timeout: float) -> float:
    """Days until the (verified) certificate of host:port expires."""
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls:
            not_after = tls.getpeercert()["notAfter"]
    expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), timezone.utc)
    return (expires - datetime.now(timezone.utc)).total_seconds() / 86400


def check(site: dict, timeout: float) -> dict:
    """{"ok": bool, "detail": str, "cert": days left or None}.

    Redirects are followed: expect is the status of the final answer.
    For https the certificate's days left are read whenever the server
    answered, even with a wrong status.
    """
    url = site["url"]
    expect = site.get("expect", 200)
    started = time.monotonic()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "site-watch"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                status, body = r.status, r.read(1_000_000)
        except urllib.error.HTTPError as e:
            status, body = e.code, e.read(1_000_000)
    except Exception as e:  # DNS, refused, TLS, timeout
        # URLError wraps the real cause (gaierror, ConnectionRefusedError, ...).
        reason = getattr(e, "reason", None)
        reason = reason if isinstance(reason, BaseException) else e
        return {"ok": False, "detail": f"{type(reason).__name__}: {reason}", "cert": None}
    took = time.monotonic() - started

    # The request above already verified the certificate; this second
    # connection only reads its expiry date, so failing to read it is noted
    # but does not make the site DOWN.
    days, note = None, ""
    parts = urlsplit(url)
    if parts.scheme == "https":
        try:
            days = cert_days(parts.hostname, parts.port or 443, timeout)
        except Exception as e:
            note = f"; certificate days not read ({type(e).__name__}: {e})"

    if status != expect:
        return {"ok": False, "detail": f"status {status}, expected {expect}{note}", "cert": days}
    text = site.get("contains")
    if text and text.encode() not in body:
        return {"ok": False, "detail": f"{text!r} not on the page{note}", "cert": days}
    return {"ok": True, "detail": f"status {status} in {took:.1f}s{note}", "cert": days}


def check_twice(site: dict, timeout: float, pause: float = RETRY_PAUSE) -> dict:
    """check(), and once more after a pause if it failed: one dropped
    connection should not notify DOWN and then BACK 15 minutes later."""
    res = check(site, timeout)
    if not res["ok"]:
        time.sleep(pause)
        res = check(site, timeout)
    return res


def check_all(sites: list[dict], timeout: float, pause: float = RETRY_PAUSE) -> list[dict]:
    """check_twice() every site, a few at once; results in the order of sites."""
    if not sites:
        return []
    with ThreadPoolExecutor(max_workers=min(WORKERS, len(sites))) as pool:
        return list(pool.map(lambda s: check_twice(s, timeout, pause), sites))


def days_text(days: float) -> str:
    left = max(math.floor(days), 0)
    return f"{left} day{'' if left == 1 else 's'}"


def changes(sites: list[dict], results: list[dict], state: dict, now: str) -> list[str]:
    """Lines for what changed since state, which it updates.

    Sites no longer in the list are dropped from state.
    """
    out = []
    for site, res in zip(sites, results):
        url = site["url"]
        before = dict(state.get(url, {"ok": True, "warned": False}))
        if not res["ok"] and before.get("ok", True):
            out.append(f"DOWN {url}: {res['detail']}")
            before = {"ok": False, "since": now, "warned": before.get("warned", False)}
        elif res["ok"] and not before.get("ok", True):
            out.append(f"BACK {url}: {res['detail']} (down since {before.get('since', '?')})")
            before = {"ok": True, "warned": before.get("warned", False)}
        days = res.get("cert")
        if days is not None:
            warn = days <= site.get("tls_days", 14)
            if warn and not before.get("warned"):
                out.append(f"CERT {url}: the certificate expires in {days_text(days)}")
            before["warned"] = warn
        state[url] = before
    keep = {s["url"] for s in sites}
    for url in list(state):
        if url not in keep:
            del state[url]
    return out


def status_lines(sites: list[dict], results: list[dict]) -> list[str]:
    if not sites:
        return ["No sites yet: add [[sites]] to config.toml."]
    out = []
    for s, r in zip(sites, results):
        cert = ""
        if r.get("cert") is not None:
            warn = " (in the warning window)" if r["cert"] <= s.get("tls_days", 14) else ""
            cert = f"; certificate {days_text(r['cert'])} left{warn}"
        out.append(f"{'OK  ' if r['ok'] else 'DOWN'} {s['url']}: {r['detail']}{cert}")
    return out


def read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, path)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Check sites; print only what changed.")
    ap.add_argument("--status", action="store_true", help="print every site now; state untouched")
    ap.add_argument("--config", type=Path, default=CONFIG, help="config file (default: config.toml)")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"site-watch: {e}", file=sys.stderr)
        return 2
    sites = cfg["sites"]
    results = check_all(sites, cfg["timeout"], RETRY_PAUSE)
    if args.status:
        print("\n".join(status_lines(sites, results)))
        return 0
    state_path = args.config.resolve().parent / "raw" / "sites" / "state.json"
    state = read_state(state_path)
    lines = changes(sites, results, state, datetime.now().strftime("%Y-%m-%d %H:%M"))
    write_state(state_path, state)
    if lines:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
