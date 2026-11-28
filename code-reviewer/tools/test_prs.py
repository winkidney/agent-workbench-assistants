#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for prs.py, with a stand-in for gh (no network).

Run: uv run tools/test_prs.py  or  python3 tools/test_prs.py
"""

import importlib.util
import json
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("prs", Path(__file__).with_name("prs.py"))
prs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prs)


class FakeGh:
    """Answers `gh search prs` from a list, filtering by --owner/--repo the way
    GitHub does (ORs within a kind, ANDs between kinds), and by
    --review-requested=@me, --review=required, --draft=false and -author:@me
    (the signed-in user is "me")."""

    def __init__(self, prs_found, heads):
        self.prs, self.heads, self.calls = prs_found, heads, []

    def __call__(self, *args):
        self.calls.append(args)
        if args[:2] == ("search", "prs"):
            owners = [args[i + 1] for i, a in enumerate(args) if a == "--owner"]
            repos = [args[i + 1] for i, a in enumerate(args) if a == "--repo"]
            out = [p for p in self.prs
                   if (not owners or p["repository"]["nameWithOwner"].split("/")[0] in owners)
                   and (not repos or p["repository"]["nameWithOwner"] in repos)
                   and ("--review-requested=@me" not in args or p["_requested"])
                   and ("--review=required" not in args or p["_required"])
                   and ("--draft=false" not in args or not p["isDraft"])
                   and ("-author:@me" not in args or p["author"]["login"] != "me")]
            return json.dumps(out)
        if args[:2] == ("pr", "view"):
            return json.dumps({"headRefOid": self.heads[(args[4], int(args[2]))],
                               "additions": 10, "deletions": 2, "changedFiles": 3})
        if args[:2] == ("auth", "status"):
            raise SystemExit("not logged in")
        raise AssertionError(args)


def pr(repo, n, title="Fix it", draft=False, requested=True, required=False, author="ana"):
    return {"number": n, "title": title, "url": f"https://github.com/{repo}/pull/{n}",
            "repository": {"nameWithOwner": repo}, "author": {"login": author}, "isDraft": draft,
            "_requested": requested, "_required": required}


class PrsTest(unittest.TestCase):
    def test_new_once_and_again_after_new_commits(self):
        gh = FakeGh([pr("acme/app", 7), pr("acme/lib", 3, "Add cache")],
                    {("acme/app", 7): "a1", ("acme/lib", 3): "b1"})
        lines, keys = prs.new_requests({}, set(), gh)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "- acme/app#7 Fix it (by ana, +10/-2 in 3 files) https://github.com/acme/app/pull/7")
        self.assertEqual(keys, ["acme/app#7@a1", "acme/lib#3@b1"])
        seen = set(keys)
        self.assertEqual(prs.new_requests({}, seen, gh), ([], []))
        gh.heads[("acme/app", 7)] = "a2"
        lines, keys = prs.new_requests({}, seen, gh)
        self.assertEqual(keys, ["acme/app#7@a2"])
        self.assertIn("— new commits", lines[0])

    def test_owner_and_repo_are_searched_separately(self):
        gh = FakeGh([pr("acme/app", 7), pr("other/tool", 3), pr("third/x", 1)],
                    {("acme/app", 7): "a", ("other/tool", 3): "b", ("third/x", 1): "c"})
        lines, _ = prs.new_requests({"owners": ["acme"], "repos": ["other/tool"]}, set(), gh)
        self.assertEqual([l.split()[1] for l in lines], ["acme/app#7", "other/tool#3"])
        searches = [c for c in gh.calls if c[:2] == ("search", "prs")]
        self.assertEqual(len(searches), 2)
        for s in searches:
            self.assertIn("--review-requested=@me", s)
            self.assertIn("--state=open", s)

    def test_found_twice_listed_once(self):
        gh = FakeGh([pr("acme/app", 7)], {("acme/app", 7): "a"})
        lines, _ = prs.new_requests({"owners": ["acme"], "repos": ["acme/app"]}, set(), gh)
        self.assertEqual(len(lines), 1)

    def test_ignore_repo_owner_or_link(self):
        found = [pr("acme/app", 7), pr("acme/app", 8), pr("acme/lib", 3), pr("noisy/big", 1), pr("ok/one", 2)]
        heads = {(p["repository"]["nameWithOwner"], p["number"]): "h" for p in found}
        cfg = {"ignore": ["acme/lib", "noisy", "https://github.com/acme/app/pull/8"]}
        lines, _ = prs.new_requests(cfg, set(), FakeGh(found, heads))
        self.assertEqual([l.split()[1] for l in lines], ["acme/app#7", "ok/one#2"])

    def test_ignore_prs_by_author_and_title_prefix(self):
        found = [pr("acme/app", 1, "Release DEV PRs (2026-11-26)", author="ReleaseBot"),
                 pr("acme/app", 2, "fix: Release notes", author="releasebot"),
                 pr("acme/app", 3, "Release DEV PRs (2026-11-26)", author="ana"),
                 pr("acme/app", 4, "Bump deps", author="bot")]
        heads = {(p["repository"]["nameWithOwner"], p["number"]): "h" for p in found}
        cfg = {"ignore_prs": [{"author": "releasebot", "title": "Release "}, {"author": "bot"}, {}]}
        gh = FakeGh(found, heads)
        lines, _ = prs.new_requests(cfg, set(), gh)
        self.assertEqual([l.split()[1] for l in lines], ["acme/app#2", "acme/app#3"])
        viewed = [c[2] for c in gh.calls if c[:2] == ("pr", "view")]
        self.assertEqual(viewed, ["2", "3"])

    def test_draft_and_title_on_one_line(self):
        gh = FakeGh([pr("acme/app", 7, "Fix\n  it\tnow", draft=True)], {("acme/app", 7): "a"})
        lines, _ = prs.new_requests({"drafts": True}, set(), gh)
        self.assertIn("acme/app#7 Fix it now (by ana", lines[0])
        self.assertIn("— draft", lines[0])

    def test_drafts_left_out_by_default_until_ready(self):
        gh = FakeGh([pr("acme/app", 7, draft=True)], {("acme/app", 7): "a"})
        self.assertEqual(prs.new_requests({}, set(), gh), ([], []))
        gh.prs[0]["isDraft"] = False
        lines, keys = prs.new_requests({}, set(), gh)
        self.assertEqual(keys, ["acme/app#7@a"])
        self.assertNotIn("— draft", lines[0])

    def test_review_required_only_when_on_and_in_scope(self):
        found = [pr("acme/app", 7),  # asked for you or your team
                 pr("acme/app", 8, requested=False, required=True),
                 pr("acme/app", 9, requested=False, required=True, author="me"),
                 pr("acme/app", 10, requested=False, required=True, draft=True),
                 pr("acme/app", 11, requested=True, required=True),
                 pr("other/x", 1, requested=False, required=True)]
        heads = {(p["repository"]["nameWithOwner"], p["number"]): "h" for p in found}
        cfg = {"owners": ["acme"]}
        lines, _ = prs.new_requests(cfg, set(), FakeGh(found, heads))
        self.assertEqual([l.split()[1] for l in lines], ["acme/app#7", "acme/app#11"])
        lines, _ = prs.new_requests({**cfg, "review_required": True}, set(), FakeGh(found, heads))
        self.assertEqual([l.split()[1] for l in lines], ["acme/app#7", "acme/app#11", "acme/app#8"])
        self.assertNotIn("— review required", lines[0])
        self.assertNotIn("— review required", lines[1])
        self.assertIn("— review required", lines[2])
        # With no owners or repos it would mean all of GitHub: not searched.
        gh = FakeGh(found, heads)
        prs.new_requests({"review_required": True}, set(), gh)
        self.assertFalse(any("--review=required" in c for c in gh.calls))

    def test_not_signed_in(self):
        with self.assertRaises(SystemExit) as e:
            prs.signed_in(FakeGh([], {}))
        self.assertIn("gh auth login", str(e.exception))


if __name__ == "__main__":
    unittest.main()
