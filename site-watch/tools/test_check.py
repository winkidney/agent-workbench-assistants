#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for check.py against a local web server (no outside network).

  uv run tools/test_check.py      or      python3 tools/test_check.py
"""

import contextlib
import http.server
import importlib.util
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the assistant folder
spec = importlib.util.spec_from_file_location("check", Path(__file__).with_name("check.py"))
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

STATUS = {"code": 200}
FLAKY = {"left": 0}  # how many /flaky requests still fail


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/slow"):
            time.sleep(2)
        code = STATUS["code"]
        if self.path == "/flaky" and FLAKY["left"] > 0:
            FLAKY["left"] -= 1
            code = 502
        self.send_response(code)
        self.end_headers()
        self.wfile.write(b"<p>Welcome home</p>")

    def log_message(self, *a):
        pass


class CheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        STATUS["code"] = 200
        check.RETRY_PAUSE = 0
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write_config(self, text: str) -> Path:
        path = self.dir / "config.toml"
        path.write_text(text)
        return path

    def run_main(self, *args) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = check.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_down_and_back_once_each(self):
        site = {"url": self.url, "contains": "Welcome"}
        state = {}
        run = lambda: check.changes([site], [check.check(site, 5)], state, "2026-11-19 10:00")
        self.assertEqual(run(), [])
        STATUS["code"] = 503
        down = run()
        self.assertEqual(len(down), 1)
        self.assertTrue(down[0].startswith("DOWN"))
        self.assertIn("status 503", down[0])
        self.assertEqual(run(), [])
        STATUS["code"] = 200
        back = run()
        self.assertTrue(back[0].startswith("BACK") and "since 2026-11-19 10:00" in back[0])
        self.assertEqual(run(), [])

    def test_text_and_refused(self):
        self.assertFalse(check.check({"url": self.url, "contains": "Goodbye"}, 5)["ok"])
        refused = check.check({"url": "http://127.0.0.1:9/"}, 2)
        self.assertFalse(refused["ok"])
        self.assertIn("ConnectionRefusedError", refused["detail"])

    def test_certificate_warns_once(self):
        site = {"url": "https://example.test/", "tls_days": 14}
        state = {}
        res = {"ok": True, "detail": "status 200", "cert": 10.2}
        lines = check.changes([site], [res], state, "t")
        self.assertEqual(lines, ["CERT https://example.test/: the certificate expires in 10 days"])
        self.assertEqual(check.changes([site], [res], state, "t"), [])
        check.changes([site], [dict(res, cert=80)], state, "t")
        self.assertEqual(len(check.changes([site], [res], state, "t")), 1)

    def test_removed_site_drops_out_of_state(self):
        a, b = {"url": "https://a.test/"}, {"url": "https://b.test/"}
        ok = {"ok": True, "detail": "status 200", "cert": None}
        state = {}
        check.changes([a, b], [ok, ok], state, "t")
        self.assertEqual(set(state), {a["url"], b["url"]})
        check.changes([a], [ok], state, "t")
        self.assertEqual(set(state), {a["url"]})

    def test_status_shows_certificate_days(self):
        sites = [{"url": "https://a.test/", "tls_days": 14}, {"url": "https://b.test/", "tls_days": 14}]
        results = [{"ok": True, "detail": "status 200 in 0.1s", "cert": 80.7},
                   {"ok": False, "detail": "status 503, expected 200", "cert": 3.2}]
        a, b = check.status_lines(sites, results)
        self.assertEqual(a, "OK   https://a.test/: status 200 in 0.1s; certificate 80 days left")
        self.assertIn("DOWN https://b.test/", b)
        self.assertIn("certificate 3 days left (in the warning window)", b)

    def test_hanging_sites_are_checked_at_once(self):
        sites = [{"url": f"{self.url}slow?{n}"} for n in range(4)]
        started = time.monotonic()
        results = check.check_all(sites, 0.5, pause=0)
        took = time.monotonic() - started
        self.assertTrue(all(not r["ok"] and "TimeoutError" in r["detail"] for r in results))
        # Each site: two tries of 0.5 s. One site after another: 4 s.
        self.assertLess(took, 2)

    def test_one_failure_is_retried(self):
        FLAKY["left"] = 1
        self.assertTrue(check.check_twice({"url": f"{self.url}flaky"}, 5, pause=0)["ok"])
        FLAKY["left"] = 2
        res = check.check_twice({"url": f"{self.url}flaky"}, 5, pause=0)
        self.assertEqual((res["ok"], res["detail"]), (False, "status 502, expected 200"))

    def test_unreadable_certificate_days_do_not_mean_down(self):
        class Answer(io.BytesIO):
            status = 200
        with mock.patch.object(check.urllib.request, "urlopen", return_value=Answer(b"hi")), \
             mock.patch.object(check, "cert_days", side_effect=ConnectionResetError("reset")):
            res = check.check({"url": "https://a.test/"}, 5)
        self.assertTrue(res["ok"])
        self.assertIsNone(res["cert"])
        self.assertIn("certificate days not read (ConnectionResetError: reset)", res["detail"])

    def test_config_errors_are_clear(self):
        cases = {
            "[[sites]]\nexpect = 200\n": "url is missing",
            '[[sites]]\nurl = "example.com"\n': "must start with http",
            '[[sites]]\nurl = "https://a.test/"\ncontain = "x"\n': "unknown key(s) contain",
            '[[sites]]\nurl = "https://a.test/"\nexpect = "200"\n': "expect must be",
            '[[sites]]\nurl = "https://a.test/"\ntls_days = -1\n': "tls_days must be",
            '[[sites]]\nurl = "https://a.test/"\n[[sites]]\nurl = "https://a.test/"\n': "#2: https://a.test/ is listed twice",
            'sites = "https://a.test/"\n': "[[sites]] tables",
            "sites = [1]\n": "must be a table",
            'timeout = 0\n': "timeout must be",
            "[[sites]\n": "config.toml:",
        }
        for text, message in cases.items():
            with self.subTest(text=text):
                path = self.write_config(text)
                with self.assertRaises(check.ConfigError) as cm:
                    check.load_config(path)
                self.assertIn(message, str(cm.exception))
        code, out, err = self.run_main("--config", str(self.write_config("[[sites]]\n")))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("url is missing", err)

    def test_config_defaults(self):
        cfg = check.load_config(self.write_config('[[sites]]\nurl = "https://a.test/"\n'))
        self.assertEqual(cfg["timeout"], 15.0)
        self.assertEqual(cfg["sites"], [{"url": "https://a.test/", "expect": 200,
                                         "contains": None, "tls_days": 14}])
        self.assertEqual(check.load_config(self.write_config(""))["sites"], [])

    def test_main_prints_only_changes_and_prunes_state(self):
        gone = "http://127.0.0.1:9/"
        config = self.write_config(
            f'timeout = 2\n[[sites]]\nurl = "{self.url}"\ncontains = "Welcome"\n'
            f'[[sites]]\nurl = "{gone}"\n')
        state_file = self.dir / "raw" / "sites" / "state.json"
        code, out, _ = self.run_main("--config", str(config))
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 1)  # the healthy site prints nothing
        self.assertTrue(lines[0].startswith(f"DOWN {gone}"))
        self.assertEqual(self.run_main("--config", str(config))[1], "")
        # Removing the refused site from the list drops it from the state.
        self.write_config(f'timeout = 2\n[[sites]]\nurl = "{self.url}"\ncontains = "Welcome"\n')
        self.assertEqual(self.run_main("--config", str(config))[1], "")
        self.assertEqual(list(json.loads(state_file.read_text())), [self.url])
        STATUS["code"] = 500
        self.assertTrue(self.run_main("--config", str(config))[1].startswith(f"DOWN {self.url}"))
        # --status prints every site and leaves the state alone.
        before = state_file.read_text()
        STATUS["code"] = 200
        code, out, _ = self.run_main("--status", "--config", str(config))
        self.assertTrue(out.startswith(f"OK   {self.url}: status 200"))
        self.assertEqual(state_file.read_text(), before)

    def test_status_without_sites(self):
        code, out, _ = self.run_main("--status", "--config", str(self.write_config("")))
        self.assertEqual((code, out.strip()), (0, "No sites yet: add [[sites]] to config.toml."))


if __name__ == "__main__":
    unittest.main()
