#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""List GitHub pull requests that ask for your review and are new.

Asks GitHub through `gh` (signed in as you) for open pull requests that
request your review (you, or a team you are in) and, with
`review_required = true`, open pull requests in the configured owners and
repos that still need an approving review (branch protection) though nobody
was named, and prints the ones not seen before, or with new commits since.
Drafts are left out unless `drafts = true`. Prints nothing when there are none,
so the routine that runs it wakes nobody. It only reads.

Settings: ../config.toml (repos, owners, ignore, ignore_prs, review_required,
drafts). Bookkeeping:
../raw/reviews/.seen (one "owner/repo#n@<head sha>" per line).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
RAW = HERE / "raw" / "reviews"
SEEN = RAW / ".seen"
SEEN_MAX = 2_000
SEARCH_FIELDS = "number,title,url,repository,author,isDraft"
VIEW_FIELDS = "headRefOid,additions,deletions,changedFiles"


def gh(*args: str) -> str:
    """Runs gh and returns what it printed; stops with its error."""
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise SystemExit("gh is not installed: https://cli.github.com")
    if done.returncode != 0:
        raise SystemExit(f"gh {args[0]}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout


def load_config(path: Path | None = None) -> dict:
    import tomllib

    p = path or HERE / "config.toml"
    if not p.exists():
        return {}
    with open(p, "rb") as f:
        return tomllib.load(f)


def signed_in(run=gh) -> None:
    try:
        run("auth", "status", "--active", "--hostname", "github.com")
    except SystemExit:
        raise SystemExit("gh is not signed in: run `gh auth login` in a terminal")


def search(cfg: dict, run=gh) -> list[dict]:
    """Open pull requests that ask for your review, in the configured places.

    Each one gets "why": "requested" (you or your team was asked) or
    "required" (it still needs an approving review, nobody named; only with
    review_required, only inside owners/repos, never your own).

    GitHub's search ORs several --owner or several --repo filters but ANDs an
    --owner with a --repo, so owners and repos are searched separately.
    """
    common = ["search", "prs", "--state=open", "--limit", "100", "--json", SEARCH_FIELDS]
    if not cfg.get("drafts", False):
        common.append("--draft=false")
    owners, repos = cfg.get("owners", []), cfg.get("repos", [])
    places = []
    if owners:
        places.append([a for o in owners for a in ("--owner", o)])
    if repos:
        places.append([a for r in repos for a in ("--repo", r)])
    kinds = [("requested", ["--review-requested=@me"], places or [[]])]
    if cfg.get("review_required", False) and places:
        # The query after "--" keeps out pull requests you opened yourself.
        kinds.append(("required", ["--review=required"], [p + ["--", "-author:@me"] for p in places]))
    found: dict[str, dict] = {}
    for why, kind, where in kinds:
        for extra in where:
            for pr in json.loads(run(*common, *kind, *extra) or "[]"):
                if pr.get("isDraft") and not cfg.get("drafts", False):
                    continue
                found.setdefault(pr.get("url", ""), {**pr, "why": why})
    return list(found.values())


def view(repo: str, number: int, run=gh) -> dict:
    return json.loads(run("pr", "view", str(number), "--repo", repo, "--json", VIEW_FIELDS))


def ignored(cfg: dict, repo: str, url: str, author: str = "", title: str = "") -> bool:
    ignore = set(cfg.get("ignore", []))
    if repo in ignore or repo.split("/")[0] in ignore or url in ignore:
        return True
    # ignore_prs: tables of author and/or title (a prefix); every field given
    # must match, so an empty table never matches everything by accident.
    for rule in cfg.get("ignore_prs", []):
        want_author, want_title = rule.get("author"), rule.get("title")
        if not (want_author or want_title):
            continue
        if want_author and want_author.lower() != author.lower():
            continue
        if want_title and not title.startswith(want_title):
            continue
        return True
    return False


def one_line(text: str) -> str:
    return " ".join((text or "").split())


def new_requests(cfg: dict, seen: set[str], run=gh) -> tuple[list[str], list[str]]:
    """Lines for the new requests, and the keys to remember."""
    lines, keys = [], []
    for pr in search(cfg, run):
        repo = pr.get("repository", {}).get("nameWithOwner", "")
        url = pr.get("url", "")
        author = pr.get("author", {}).get("login", "?")
        title = one_line(pr.get("title", ""))
        if not repo or ignored(cfg, repo, url, author, title):
            continue
        n = pr["number"]
        info = view(repo, n, run)
        key = f"{repo}#{n}@{info.get('headRefOid', '')}"
        if key in seen:
            continue
        keys.append(key)
        again = any(k.startswith(f"{repo}#{n}@") for k in seen)
        size = (f"+{info.get('additions', 0)}/-{info.get('deletions', 0)}"
                f" in {info.get('changedFiles', 0)} files")
        notes = "".join([" — review required" if pr.get("why") == "required" else "",
                         " — draft" if pr.get("isDraft") else "",
                         " — new commits" if again else ""])
        lines.append(f"- {repo}#{n} {title} (by {author}, {size}){notes} {url}")
    return lines, keys


def main() -> int:
    cfg = load_config()
    signed_in()
    seen_list = SEEN.read_text().split() if SEEN.exists() else []
    lines, keys = new_requests(cfg, set(seen_list))
    if keys:
        RAW.mkdir(parents=True, exist_ok=True)
        SEEN.write_text("\n".join((seen_list + keys)[-SEEN_MAX:]) + "\n")
    if lines:
        many = len(lines) != 1
        print(f"{len(lines)} pull request{'s' if many else ''} ask{'' if many else 's'} for your review:")
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
