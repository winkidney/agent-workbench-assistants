#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Print new releases of the GitHub repositories in ../config.toml.

Reads each repository's recent releases through `gh api` (signed in: higher
rate limits), or GitHub's public API when gh is missing or fails. Prints each
new release with its notes cut to about 2 KB and keeps the full notes in
raw/releases/<owner>-<name>/<tag>.md; prints nothing when there are none.
The first look at a repository prints only its latest release and marks the
older ones as seen; skipped pre-releases are marked as seen too.

A repository that cannot be read (rate limit, renamed or removed, network)
gets a one-line error on stderr and does not stop the others. Exit status:
0, or 1 when every repository failed or config.toml cannot be read.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
RAW = HERE / "raw" / "releases"
SEEN = RAW / ".seen"
NOTES_MAX = 2_000
# Enough to reach the latest stable release past a run of pre-releases
# (openai/codex publishes many alphas between stable ones).
PER_PAGE = 30
REPO_RE = re.compile(r"[\w.-]+/[\w.-]+")


class FetchError(Exception):
    """A repository could not be read; the message is one line."""


def load_config(path: Path | None = None) -> dict:
    import tomllib

    with open(path or HERE / "config.toml", "rb") as f:
        return tomllib.load(f)


def http_error(code: int, headers=None, detail: str = "") -> FetchError:
    """A one-line error for an HTTP status from GitHub."""
    headers = headers or {}
    if code == 404:
        return FetchError("not found on GitHub (renamed, removed or private?); check the name in config.toml")
    if code == 429 or (code == 403 and (headers.get("X-RateLimit-Remaining") == "0" or "rate limit" in detail.lower())):
        reset = headers.get("X-RateLimit-Reset") or ""
        when = f" until {time.strftime('%H:%M', time.localtime(int(reset)))}" if reset.isdigit() else ""
        return FetchError(f"GitHub rate limit reached{when}; `gh auth login` raises the limit")
    detail = " ".join(detail.split())[:100]
    return FetchError(f"GitHub answered HTTP {code}" + (f": {detail}" if detail else ""))


def fetch(repo: str, run=subprocess.run, urlopen=urllib.request.urlopen) -> list[dict]:
    """The repository's recent releases. Raises FetchError."""
    if not REPO_RE.fullmatch(repo):
        raise FetchError("not a GitHub repository; write it as owner/name in config.toml")
    path = f"repos/{repo}/releases?per_page={PER_PAGE}"
    try:
        done = run(["gh", "api", path], capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        done = None
    if done is not None:
        if done.returncode == 0:
            return _releases(done.stdout)
        # gh says e.g. "gh: Not Found (HTTP 404)". A 404 is final; anything
        # else (not signed in, network, its own limit) tries the public API.
        m = re.search(r"HTTP (\d{3})", done.stderr or "")
        if m and m.group(1) == "404":
            raise http_error(404)
    req = urllib.request.Request(
        "https://api.github.com/" + path,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "release-watch"},
    )
    try:
        with urlopen(req, timeout=60) as r:
            return _releases(r.read())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read() or b"{}").get("message", "")
        except (ValueError, AttributeError, OSError):
            detail = ""
        raise http_error(e.code, e.headers, str(detail)) from None
    except (urllib.error.URLError, OSError) as e:
        raise FetchError(f"cannot reach GitHub: {getattr(e, 'reason', e)}") from None


def _releases(text: str | bytes) -> list[dict]:
    try:
        data = json.loads(text)
    except ValueError:
        raise FetchError("GitHub sent something that is not JSON") from None
    if not isinstance(data, list):
        msg = data.get("message", "") if isinstance(data, dict) else ""
        raise FetchError(f"GitHub sent an unexpected answer: {str(msg)[:100]}")
    return [r for r in data if isinstance(r, dict) and r.get("tag_name")]


def safe(name: str) -> str:
    return re.sub(r"[^\w.-]+", "-", name).strip("-") or "release"


def cut(notes: str, where: str) -> str:
    """Notes cut to about NOTES_MAX characters, at a line end when one is near."""
    if len(notes) <= NOTES_MAX:
        return notes
    short = notes[:NOTES_MAX]
    nl = short.rfind("\n")
    if nl > NOTES_MAX // 2:
        short = short[:nl]
    return short.rstrip() + f"\n[… cut; full notes in {where}]"


def new_releases(cfg: dict, seen: set[str], get=None, raw: Path | None = None) -> tuple[list[str], list[str], dict[str, str]]:
    """(one block per new release, keys to mark as seen, {repo: error})."""
    get, raw = get or fetch, raw or RAW
    out, keys, errors = [], [], {}
    for repo in cfg.get("repos", []):
        try:
            fetched = [r for r in get(repo) if not r.get("draft")]
        except FetchError as e:
            errors[repo] = str(e)
            continue
        # Newest first by publish date; GitHub lists by creation date.
        fetched.sort(key=lambda r: r.get("published_at") or "", reverse=True)
        releases = [r for r in fetched if cfg.get("prereleases") or not r.get("prerelease")]
        first_look = not any(k.startswith(repo + "@") for k in seen)
        if first_look:
            if not fetched:
                print(f"release-watch: {repo}: no releases on GitHub yet (some projects publish tags only)", file=sys.stderr)
            releases = releases[:1]
        # What is not printed counts as seen: older ones on the first look, and
        # skipped pre-releases, so turning pre-releases on later shows only newer ones.
        keys += [f"{repo}@{r['tag_name']}" for r in fetched if r not in releases and f"{repo}@{r['tag_name']}" not in seen]
        new = [r for r in releases if f"{repo}@{r['tag_name']}" not in seen]
        # A full page with nothing seen on it: older new releases may lie beyond.
        gap = not first_look and len(fetched) >= PER_PAGE and new and len(new) == len(releases)
        for i, r in enumerate(reversed(new)):
            keys.append(f"{repo}@{r['tag_name']}")
            notes = (r.get("body") or "").strip()
            path = raw / safe(repo.replace("/", "-")) / f"{safe(r['tag_name'])}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# {repo} {r['tag_name']}\n\n{r.get('html_url', '')}\n\n{notes}\n", encoding="utf-8")
            where = f"raw/releases/{path.parent.name}/{path.name}"
            date = (r.get("published_at") or "")[:10]
            pre = ", pre-release" if r.get("prerelease") else ""
            warn = f"(Older new releases may be missing: https://github.com/{repo}/releases)\n" if gap and i == 0 else ""
            out.append(f"## {repo} {r['tag_name']} ({date}{pre})\n{warn}{r.get('html_url', '')}\n\n{cut(notes, where)}\n")
    return out, keys, errors


def main() -> int:
    try:
        cfg = load_config()
    except (OSError, ValueError) as e:
        print(f"release-watch: config.toml: {e}", file=sys.stderr)
        return 1
    seen = SEEN.read_text(encoding="utf-8").split() if SEEN.exists() else []
    out, keys, errors = new_releases(cfg, set(seen))
    RAW.mkdir(parents=True, exist_ok=True)
    SEEN.write_text("".join(k + "\n" for k in dict.fromkeys(seen + keys)), encoding="utf-8")
    for repo, err in errors.items():
        print(f"release-watch: {repo}: {err}", file=sys.stderr)
    if out:
        print(f"{len(out)} new release{'s' if len(out) != 1 else ''}:\n")
        print("\n".join(out))
        # Only alongside news, so a failing repository alone never wakes anyone.
        for repo, err in errors.items():
            print(f"Could not check {repo}: {err}")
    repos = cfg.get("repos", [])
    return 1 if repos and len(errors) == len(repos) else 0


if __name__ == "__main__":
    sys.exit(main())
