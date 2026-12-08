#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for bili_common (no network): uv run tools/test_bili_common.py"""

from __future__ import annotations

import io
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bili_common as bc  # noqa: E402


class FakeResp(io.BytesIO):
    def __init__(self, body: bytes):
        super().__init__(body)
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener_for(answers: dict):
    """An opener answering by URL path; records the requests."""
    calls = []

    def open_(req, timeout=0):
        calls.append(req)
        path = urllib.parse.urlsplit(req.full_url).path
        return FakeResp(json.dumps(answers[path]).encode())

    open_.calls = calls
    return open_


class TestWbi(unittest.TestCase):
    def test_known_vector(self):
        # The worked example in bilibili-API-collect's wbi.md.
        signed = bc.sign_wbi({"foo": "114", "bar": "514", "zab": 1919810}, "7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45", now=1702204169)
        self.assertEqual(signed["wts"], "1702204169")
        self.assertEqual(signed["w_rid"], "8f6f2b5b3d485fe1886cec6a0be8c5d4")

    def test_strips_reserved_and_quotes_spaces(self):
        a = bc.sign_wbi({"keyword": "a b(c)!"}, "x" * 32, "y" * 32, now=1)
        self.assertEqual(a["keyword"], "a bc")
        self.assertEqual(len(a["w_rid"]), 32)

    def test_key_from_url(self):
        self.assertEqual(bc.key_from_url("https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png"), "7cd084941338484aae1ad9425b84077c")


class TestCookies(unittest.TestCase):
    def write(self, data, mode=0o600):
        d = tempfile.mkdtemp()
        p = Path(d) / "c.json"
        p.write_text(json.dumps(data))
        os.chmod(p, mode)
        return p

    def test_reads_biliup_file(self):
        p = self.write({"cookie_info": {"cookies": [{"name": "SESSDATA", "value": "s"}, {"name": "bili_jct", "value": "j"}]}})
        self.assertEqual(bc.read_cookies(p), {"SESSDATA": "s", "bili_jct": "j"})

    def test_missing(self):
        with self.assertRaisesRegex(bc.BiliError, "登录"):
            bc.read_cookies(Path("/nonexistent/c.json"))

    @unittest.skipIf(os.name == "nt", "posix modes")
    def test_refuses_open_file(self):
        p = self.write({"cookie_info": {"cookies": [{"name": "SESSDATA", "value": "s"}]}}, 0o644)
        with self.assertRaisesRegex(bc.BiliError, "chmod 600"):
            bc.read_cookies(p)

    def test_not_biliup_file_does_not_leak(self):
        p = self.write({"something": "secretvalue"})
        with self.assertRaises(bc.BiliError) as cm:
            bc.read_cookies(p)
        self.assertNotIn("secretvalue", str(cm.exception))

    def test_cookie_path(self):
        self.assertEqual(bc.cookie_path({"cookie_file": "x.json"}, Path("/s")), Path("/s/x.json"))
        self.assertEqual(bc.cookie_path({"cookie_file": "/abs/x.json"}), Path("/abs/x.json"))


class TestClient(unittest.TestCase):
    def test_codes(self):
        bc.check_code({"code": 0, "data": {}})
        for code, pat in ((-101, "登录已失效"), (-352, "风控"), (-400, "-400")):
            with self.assertRaisesRegex(bc.BiliError, pat):
                bc.check_code({"code": code, "message": "x"})
        with self.assertRaisesRegex(bc.BiliError, "v_voucher"):
            bc.check_code({"code": 0, "data": {"v_voucher": "v"}})

    def test_paces_and_sends_cookies(self):
        sleeps = []
        clock = iter([0.0, 0.1, 0.2, 0.3])
        op = opener_for({"/x": {"code": 0, "data": 1}})
        c = bc.Client({"SESSDATA": "s"}, opener=op, sleep=sleeps.append, clock=lambda: next(clock))
        c.get_json("https://api.bilibili.com/x", {"a": 1})
        c.get_json("https://api.bilibili.com/x")
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], bc.MIN_GAP - 0.1)
        self.assertEqual(op.calls[0].get_header("Cookie"), "SESSDATA=s")
        self.assertIn("a=1", op.calls[0].full_url)

    def test_buvid_and_wbi(self):
        op = opener_for({
            "/x/frontend/finger/spi": {"code": 0, "data": {"b_3": "B3", "b_4": "B4"}},
            "/x/web-interface/nav": {"code": -101, "data": {"wbi_img": {"img_url": "https://h/a/" + "k" * 32 + ".png", "sub_url": "https://h/a/" + "m" * 32 + ".png"}}},
            "/s": {"code": 0, "data": {"ok": 1}},
        })
        c = bc.Client(opener=op, sleep=lambda s: None)
        c.ensure_buvid()
        self.assertEqual(c.cookies["buvid3"], "B3")
        c.get_wbi("https://api.bilibili.com/s", {"q": "x"})
        self.assertIn("w_rid=", op.calls[-1].full_url)
        self.assertIn("buvid3=B3", op.calls[-1].get_header("Cookie"))


class TestFormat(unittest.TestCase):
    def test_helpers(self):
        self.assertEqual(bc.strip_em('<em class="keyword">Godot</em> &amp; AI'), "Godot & AI")
        self.assertEqual(bc.fmt_num(12345), "1.2万")
        self.assertEqual(bc.fmt_num(None), "-")
        self.assertEqual(bc.fmt_delta(3), "+3")
        self.assertEqual(bc.fmt_delta(0), "0")
        self.assertEqual(bc.fmt_delta(-2), "-2")


class TestIPv4(unittest.TestCase):
    def test_connection_resolves_ipv4_only(self):
        seen = []

        def gai(host, port, family=0, kind=0, *a):
            seen.append(family)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        try:
            with mock.patch.object(bc.socket, "getaddrinfo", gai):
                sock = bc.ipv4_connection(("api.bilibili.com", srv.getsockname()[1]), timeout=5)
            self.assertEqual(sock.family, socket.AF_INET)
            self.assertEqual(sock.gettimeout(), 5)
            sock.close()
        finally:
            srv.close()
        self.assertEqual(seen, [socket.AF_INET])

    def test_no_ipv4_address_is_an_oserror(self):
        with mock.patch.object(bc.socket, "getaddrinfo", lambda *a, **k: []):
            with self.assertRaises(OSError):
                bc.ipv4_connection(("example.invalid", 443), timeout=1)

    def test_client_uses_ipv4_connections_by_default(self):
        opener = bc.Client()._open.__self__
        kinds = {type(h).__name__ for h in opener.handlers}
        self.assertIn("_IPv4HTTPSHandler", kinds)
        self.assertIn("_IPv4HTTPHandler", kinds)
        self.assertNotIn("HTTPSHandler", kinds)
        conn = bc._IPv4HTTPSConnection("api.bilibili.com")
        self.assertIs(conn._create_connection, bc.ipv4_connection)


class TestFindBiliup(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.home = self.dir / "home"
        self.exe = self.make(self.dir / "bin" / "biliup")
        self.nopath = mock.patch.dict(os.environ, {"PATH": str(self.dir / "empty")})

    def make(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return path

    def find(self, config):
        return bc.find_biliup(config, home=self.home)

    def test_config_path_used_when_it_exists_here(self):
        with self.nopath:
            self.assertEqual(self.find({"biliup": str(self.exe)}), str(self.exe))

    def test_config_path_from_another_computer_is_skipped(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.exe.parent)}):
            self.assertEqual(self.find({"biliup": "/elsewhere/bin/biliup"}), str(self.exe))

    def test_falls_back_to_path(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.exe.parent)}):
            self.assertEqual(self.find({}), str(self.exe))
            self.assertEqual(self.find({"biliup": ""}), str(self.exe))

    def test_then_local_bin(self):
        local = self.make(self.home / ".local" / "bin" / ("biliup.exe" if os.name == "nt" else "biliup"))
        with self.nopath:
            self.assertEqual(self.find({"biliup": "/elsewhere/biliup"}), str(local))

    def test_none_anywhere_is_an_error(self):
        with self.nopath, self.assertRaises(bc.BiliError) as e:
            self.find({"biliup": "/elsewhere/biliup"})
        self.assertIn("Install", str(e.exception))
        self.assertIn("/elsewhere/biliup", str(e.exception))

if __name__ == "__main__":
    unittest.main()
