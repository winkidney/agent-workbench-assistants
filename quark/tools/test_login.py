#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""Tests for login.py (no browser, no network, no kuake binary): uv run tools/test_login.py"""
import io
import json
import shutil
import sqlite3
import subprocess
import tempfile
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import login  # noqa: E402

COOKIES = [
    {"name": "__pus", "value": "PUSSECRETVALUE"},
    {"name": "__puus", "value": "PUUSSECRETVALUE"},
    {"name": "b-user-id", "value": "abc123"},
]


class Helpers(unittest.TestCase):
    def test_header(self):
        self.assertEqual(login.cookie_header(COOKIES),
                         "__pus=PUSSECRETVALUE; __puus=PUUSSECRETVALUE; b-user-id=abc123")

    def test_header_last_duplicate_wins(self):
        self.assertEqual(login.cookie_header([{"name": "a", "value": "1"}, {"name": "a", "value": "2"}]), "a=2")

    def test_has_login(self):
        self.assertTrue(login.has_login(COOKIES))
        self.assertFalse(login.has_login(COOKIES[:1]))
        self.assertFalse(login.has_login([{"name": "__pus", "value": "x"}, {"name": "__puus", "value": ""}]))

    def test_scrub(self):
        s = login.scrub("saved __pus=PUSSECRETVALUE and PUUSSECRETVALUE", COOKIES)
        self.assertNotIn("SECRET", s)


class FirefoxCookies(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="quarklogintest-"))

    def tearDown(self):
        shutil.rmtree(self.dir)

    def make_db(self, rows):
        con = sqlite3.connect(self.dir / "cookies.sqlite")
        con.execute("CREATE TABLE moz_cookies (host TEXT, path TEXT, name TEXT, value TEXT, expiry INTEGER)")
        con.executemany("INSERT INTO moz_cookies VALUES (?,?,?,?,?)", rows)
        con.commit()
        con.close()

    def test_no_db_yet(self):
        self.assertEqual(login.read_cookies(self.dir), [])

    def test_filters_host_path_expiry(self):
        future_s, future_ms, past = 4_000_000_000, 4_000_000_000_000, 1_000_000_000
        self.make_db([
            (".quark.cn", "/", "__pus", "P", future_s),
            ("pan.quark.cn", "/", "__puus", "PU", future_ms),
            (".pan.quark.cn", "/", "sess", "S", 0),
            ("drive.quark.cn", "/", "other_host", "x", future_s),
            (".evilquark.cn", "/", "evil", "x", future_s),
            (".quark.cn", "/api", "deep_path", "x", future_s),
            (".quark.cn", "/", "expired", "x", past),
        ])
        got = login.read_cookies(self.dir)
        self.assertEqual(sorted(c["name"] for c in got), ["__pus", "__puus", "sess"])
        self.assertTrue(login.has_login(got))

    def test_domain_matches(self):
        self.assertTrue(login.domain_matches(".quark.cn"))
        self.assertTrue(login.domain_matches(".pan.quark.cn"))
        self.assertFalse(login.domain_matches("quark.cn"))
        self.assertFalse(login.domain_matches(".k.cn.evil"))


class PickBrowser(unittest.TestCase):
    def test_auto_prefers_firefox(self):
        with mock.patch.object(login.shutil, "which", return_value="/usr/bin/firefox"):
            self.assertEqual(login.pick_browser("auto"), ("firefox", "/usr/bin/firefox"))
            self.assertEqual(login.pick_browser("chrome"), ("chrome", None))

    def test_auto_falls_back_to_chrome(self):
        with mock.patch.object(login.shutil, "which", return_value=None):
            self.assertEqual(login.pick_browser("auto"), ("chrome", None))
            with self.assertRaises(SystemExit):
                login.pick_browser("firefox")


class Save(unittest.TestCase):
    def run_save(self, stdout, code=0):
        done = subprocess.CompletedProcess([], code, stdout=stdout, stderr="")
        with mock.patch.object(login.kuake, "install", return_value=Path("/bin/kuake")), \
             mock.patch.object(login.kuake, "load_config", return_value={}), \
             mock.patch.object(login.subprocess, "run", return_value=done) as run, \
             mock.patch.dict(login.os.environ, {"KUAKE_PUS": "old", "KUAKE_DEBUG": "1"}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = login.save(COOKIES)
        return rc, buf.getvalue(), run

    def test_passes_cookie_by_env_only(self):
        rc, out, run = self.run_save(json.dumps({"success": True, "message": "saved"}))
        self.assertEqual(rc, 0)
        args, kw = run.call_args
        self.assertEqual(args[0], ["/bin/kuake", "auth", "save"])
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)
        env = kw["env"]
        self.assertEqual(env["KUAKE_COOKIE"], login.cookie_header(COOKIES))
        self.assertEqual(env["KUAKE_LOAD_DOTENV"], "0")
        self.assertNotIn("KUAKE_PUS", env)
        self.assertNotIn("KUAKE_DEBUG", env)
        self.assertEqual(json.loads(out)["cookie_names"], ["__pus", "__puus", "b-user-id"])

    def test_never_prints_values(self):
        rc, out, _ = self.run_save(json.dumps({"success": True, "message": "cookie __pus=PUSSECRETVALUE"}))
        self.assertNotIn("SECRET", out)
        rc, out, _ = self.run_save("not json PUUSSECRETVALUE", code=1)
        self.assertEqual(rc, 1)
        self.assertNotIn("SECRET", out)

    def test_binary_that_will_not_start(self):
        err = io.StringIO()
        with mock.patch.object(login.kuake, "install", return_value=Path("/bin/kuake")), \
             mock.patch.object(login.kuake, "load_config", return_value={}), \
             mock.patch.object(login.subprocess, "run", side_effect=OSError(8, "Exec format error")), \
             mock.patch.object(login.kuake.platform, "system", return_value="Darwin"), \
             mock.patch.object(login.kuake.platform, "machine", return_value="arm64"), \
             mock.patch("sys.stderr", err):
            self.assertEqual(login.save(COOKIES), 1)
        self.assertIn("login.py: could not start kuake", err.getvalue())
        self.assertIn("softwareupdate --install-rosetta", err.getvalue())
        self.assertNotIn("SECRET", err.getvalue())

    def test_failure_reported(self):
        rc, out, _ = self.run_save(json.dumps({"success": False, "message": "bad"}), code=1)
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(out)["success"])


if __name__ == "__main__":
    unittest.main()
