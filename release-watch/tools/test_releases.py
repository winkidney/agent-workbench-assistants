#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for releases.py, without the network.

    uv run tools/test_releases.py   or   python3 tools/test_releases.py
"""

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("releases", Path(__file__).with_name("releases.py"))
releases = importlib.util.module_from_spec(spec)
spec.loader.exec_module(releases)


def rel(tag, body="Fixes.", pre=False, day=19, draft=False):
    return {"tag_name": tag, "body": body, "html_url": f"https://github.com/o/r/releases/tag/{tag}", "published_at": f"2026-11-{day:02d}T09:00:00Z", "prerelease": pre, "draft": draft}


def feed_get(feed):
    def get(repo):
        value = feed[repo]
        if isinstance(value, Exception):
            raise value
        return list(value)

    return get


class Done:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class NewReleasesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw = Path(self.tmp.name) / "raw" / "releases"
        self.stderr = io.StringIO()
        self.enterContext(contextlib.redirect_stderr(self.stderr))

    def tearDown(self):
        self.tmp.cleanup()

    def run_(self, cfg, seen, feed):
        return releases.new_releases(cfg, seen, feed_get(feed), self.raw)

    def test_first_look_then_new_ones(self):
        feed = {"o/r": [rel("v3", day=3), rel("v2", day=2), rel("v1", day=1)]}
        out, keys, errors = self.run_({"repos": ["o/r"]}, set(), feed)
        self.assertEqual(len(out), 1)
        self.assertIn("## o/r v3", out[0])
        self.assertEqual(sorted(keys), ["o/r@v1", "o/r@v2", "o/r@v3"])
        self.assertEqual(errors, {})
        seen = set(keys)
        self.assertEqual(self.run_({"repos": ["o/r"]}, seen, feed)[:2], ([], []))
        feed["o/r"][:0] = [rel("v5-rc1", pre=True, day=6), rel("v4", "x" * 3000, day=5)]
        out, keys, _ = self.run_({"repos": ["o/r"]}, seen, feed)
        self.assertEqual(len(out), 1)
        self.assertIn("v4", out[0])
        self.assertIn("[… cut; full notes in raw/releases/o-r/v4.md]", out[0])
        self.assertLess(len(out[0]), 2_300)
        self.assertEqual((self.raw / "o-r" / "v4.md").read_text().count("x"), 3000)
        # The skipped pre-release is marked as seen, so it never shows later.
        self.assertEqual(sorted(keys), ["o/r@v4", "o/r@v5-rc1"])
        seen |= set(keys)
        feed["o/r"].insert(0, rel("v6-rc1", pre=True, day=7))
        out, _, _ = self.run_({"repos": ["o/r"], "prereleases": True}, seen, feed)
        self.assertEqual(len(out), 1)
        self.assertIn("v6-rc1 (2026-11-07, pre-release)", out[0])

    def test_first_look_skips_prereleases_and_drafts(self):
        feed = {"o/r": [rel("v2-alpha", pre=True, day=9), rel("v2-draft", draft=True, day=9), rel("v1", day=1)]}
        out, keys, _ = self.run_({"repos": ["o/r"]}, set(), feed)
        self.assertEqual(len(out), 1)
        self.assertIn("## o/r v1", out[0])
        self.assertEqual(sorted(keys), ["o/r@v1", "o/r@v2-alpha"])

    def test_first_look_with_only_prereleases_marks_repo_known(self):
        feed = {"o/r": [rel("v1-alpha", pre=True)]}
        out, keys, _ = self.run_({"repos": ["o/r"]}, set(), feed)
        self.assertEqual((out, keys), ([], ["o/r@v1-alpha"]))
        feed["o/r"].insert(0, rel("v1", day=20))
        out, _, _ = self.run_({"repos": ["o/r"]}, set(keys), feed)
        self.assertIn("## o/r v1", out[0])

    def test_no_releases_is_noted_not_failed(self):
        out, keys, errors = self.run_({"repos": ["o/r"]}, set(), {"o/r": []})
        self.assertEqual((out, keys, errors), ([], [], {}))
        self.assertIn("o/r: no releases", self.stderr.getvalue())

    def test_sorted_by_publish_date_oldest_printed_first(self):
        feed = {"o/r": [rel("v3", day=3), rel("v1", day=1)]}
        seen = set(self.run_({"repos": ["o/r"]}, set(), feed)[1])
        # GitHub lists by creation date; v5 was created before v4 but published after.
        feed["o/r"][:0] = [rel("v4", day=4), rel("v5", day=5)]
        out, _, _ = self.run_({"repos": ["o/r"]}, seen, feed)
        self.assertEqual([b.split()[2] for b in out], ["v4", "v5"])

    def test_one_failing_repo_does_not_hide_others(self):
        feed = {"bad/repo": releases.FetchError("not found on GitHub"), "o/r": [rel("v1")]}
        out, keys, errors = self.run_({"repos": ["bad/repo", "o/r"]}, set(), feed)
        self.assertEqual(len(out), 1)
        self.assertEqual(keys, ["o/r@v1"])
        self.assertEqual(errors, {"bad/repo": "not found on GitHub"})

    def test_full_page_of_new_releases_warns(self):
        seen = {"o/r@v0"}
        feed = {"o/r": [rel(f"v{n}", day=n % 28 + 1) for n in range(1, releases.PER_PAGE + 1)]}
        out, _, _ = self.run_({"repos": ["o/r"]}, seen, feed)
        self.assertEqual(len(out), releases.PER_PAGE)
        self.assertEqual(sum("may be missing" in b for b in out), 1)

    def test_cut_at_line_end(self):
        notes = ("line of notes\n" * 400).strip()
        short = releases.cut(notes, "raw/releases/o-r/v1.md")
        self.assertLessEqual(len(short.split("\n[…")[0]), releases.NOTES_MAX)
        self.assertTrue(short.split("\n[…")[0].endswith("line of notes"))
        self.assertEqual(releases.cut("short", "x"), "short")


class FetchTest(unittest.TestCase):
    def test_bad_name(self):
        with self.assertRaises(releases.FetchError):
            releases.fetch("not a repo", run=self.fail, urlopen=self.fail)

    def test_gh_success(self):
        run = mock.Mock(return_value=Done(0, json.dumps([rel("v1")])))
        self.assertEqual(releases.fetch("o/r", run=run, urlopen=self.fail)[0]["tag_name"], "v1")
        self.assertIn("repos/o/r/releases?per_page=30", run.call_args[0][0])

    def test_gh_404_is_final(self):
        run = mock.Mock(return_value=Done(1, "{}", "gh: Not Found (HTTP 404)"))
        with self.assertRaisesRegex(releases.FetchError, "not found on GitHub"):
            releases.fetch("o/gone", run=run, urlopen=self.fail)

    def test_public_api_when_gh_missing(self):
        run = mock.Mock(side_effect=FileNotFoundError)
        urlopen = mock.Mock(return_value=io.BytesIO(json.dumps([rel("v1")]).encode()))
        self.assertEqual(releases.fetch("o/r", run=run, urlopen=urlopen)[0]["tag_name"], "v1")

    def http(self, code, headers, body=b"{}"):
        err = urllib.error.HTTPError("https://api.github.com/x", code, "err", headers, io.BytesIO(body))
        run = mock.Mock(return_value=Done(1, "", "gh: To get started with GitHub CLI, please run: gh auth login"))
        return lambda: releases.fetch("o/r", run=run, urlopen=mock.Mock(side_effect=err))

    def test_rate_limit(self):
        fetch = self.http(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1795100000"}, b'{"message": "API rate limit exceeded for 1.2.3.4."}')
        with self.assertRaisesRegex(releases.FetchError, r"rate limit reached until \d\d:\d\d"):
            fetch()
        with self.assertRaisesRegex(releases.FetchError, "rate limit"):
            self.http(429, {})()

    def test_public_404_and_other_status(self):
        with self.assertRaisesRegex(releases.FetchError, "renamed, removed"):
            self.http(404, {})()
        with self.assertRaisesRegex(releases.FetchError, "HTTP 502: Bad gateway"):
            self.http(502, {}, b'{"message": "Bad\\ngateway"}')()

    def test_network_error_and_bad_json(self):
        run = mock.Mock(side_effect=subprocess.TimeoutExpired("gh", 60))
        with self.assertRaisesRegex(releases.FetchError, "cannot reach GitHub"):
            releases.fetch("o/r", run=run, urlopen=mock.Mock(side_effect=urllib.error.URLError("no route")))
        with self.assertRaisesRegex(releases.FetchError, "unexpected answer"):
            releases.fetch("o/r", run=mock.Mock(return_value=Done(0, '{"message": "Moved"}')), urlopen=self.fail)

    def test_messages_are_one_line(self):
        for err in (releases.http_error(404), releases.http_error(429), releases.http_error(500, {}, "a\nb")):
            self.assertNotIn("\n", str(err))


class MainTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "config.toml").write_text('repos = ["bad/repo", "o/r"]\n')
        raw = self.dir / "raw" / "releases"
        for name, value in (("HERE", self.dir), ("RAW", raw), ("SEEN", raw / ".seen")):
            patcher = mock.patch.object(releases, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, feed):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(releases, "fetch", feed_get(feed)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = releases.main()
        return code, out.getvalue(), err.getvalue()

    def test_partial_failure_exits_zero_and_reports(self):
        code, out, err = self.main({"bad/repo": releases.FetchError("not found on GitHub"), "o/r": [rel("v1")]})
        self.assertEqual(code, 0)
        self.assertIn("1 new release:", out)
        self.assertIn("Could not check bad/repo: not found on GitHub", out)
        self.assertEqual(err, "release-watch: bad/repo: not found on GitHub\n")
        # Nothing new: silent on stdout, error still on stderr, exit 0.
        code, out, err = self.main({"bad/repo": releases.FetchError("not found on GitHub"), "o/r": [rel("v1")]})
        self.assertEqual((code, out), (0, ""))
        self.assertIn("bad/repo", err)
        self.assertEqual((self.dir / "raw" / "releases" / ".seen").read_text(), "o/r@v1\n")

    def test_every_repo_failing_exits_one(self):
        boom = releases.FetchError("GitHub rate limit reached")
        code, out, err = self.main({"bad/repo": boom, "o/r": boom})
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err.count("\n"), 2)

    def test_unreadable_config_exits_one(self):
        (self.dir / "config.toml").write_text("repos = [\n")
        code, out, err = self.main({})
        self.assertEqual((code, out), (1, ""))
        self.assertIn("config.toml", err)


if __name__ == "__main__":
    unittest.main()
