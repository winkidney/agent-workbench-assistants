#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for video_qr (no network): uv run tools/test_video_qr.py

The OpenCV round trip runs the command itself, which brings OpenCV in with
`uv run --with opencv-python-headless`; it is skipped when uv has no
OpenCV in its cache (the test runs uv offline).
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import video_qr as vq  # noqa: E402

TOOLS = Path(__file__).resolve().parent
OFFLINE = dict(os.environ, UV_OFFLINE="1")


def cv2_available() -> bool:
    # The round trip runs the command through uv offline, so OpenCV must be
    # in uv's cache; an OpenCV installed elsewhere does not count.
    if not shutil.which("uv"):
        return False
    p = subprocess.run(["uv", "run", "--quiet", "--with", "opencv-python-headless", "python", "-c", "import cv2"],
                       capture_output=True, env=OFFLINE, timeout=300)
    return p.returncode == 0


def read_png(path: Path) -> tuple[int, int, bytes]:
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, w, h = 8, b"", 0, 0
    while pos < len(data):
        n, tag = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        if tag == b"IHDR":
            w, h = struct.unpack(">II", body[:8])
        elif tag == b"IDAT":
            idat += body
        pos += 12 + n
    return w, h, zlib.decompress(idat)


class TestTables(unittest.TestCase):
    def test_format_bits_level_m(self):
        # ISO/IEC 18004 table C.1, level M, masks 0–7.
        want = [0x5412, 0x5125, 0x5E7C, 0x5B4B, 0x45F9, 0x40CE, 0x4F97, 0x4AA0]
        self.assertEqual([vq.format_bits(m) for m in range(8)], want)

    def test_version_bits(self):
        self.assertEqual([vq.version_bits(v) for v in (7, 8, 9)], [0x07C94, 0x085BC, 0x09A99])

    def test_reed_solomon_standard_example(self):
        # The "01234567" 1-M example of ISO/IEC 18004 annex I.
        data = [0x10, 0x20, 0x0C, 0x56, 0x61, 0x80, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11]
        self.assertEqual(vq.rs_remainder(data, 10), [0xA5, 0x24, 0xD4, 0xC1, 0xED, 0x36, 0xC7, 0x87, 0x2C, 0x55])

    def test_codeword_counts(self):
        for v, (data, ec, groups, _) in vq.SPECS_M.items():
            self.assertEqual(sum(c * n for c, n in groups), data)
            self.assertEqual(len(vq.codewords(b"x", v)), data + ec * sum(c for c, _ in groups))


class TestMatrix(unittest.TestCase):
    def test_version_grows_with_length(self):
        self.assertEqual(len(vq.encode("a")), 21)
        self.assertEqual(len(vq.encode("a" * 14)), 21)
        self.assertEqual(len(vq.encode("a" * 15)), 25)
        self.assertEqual(len(vq.encode("a" * 180)), 53)
        with self.assertRaises(vq.VideoError):
            vq.encode("a" * 181)

    def test_function_patterns(self):
        for text in ("https://example.com/", "x" * 130):
            m = vq.encode(text)
            n = len(m)
            for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
                ring = [m[r0][c0 + i] for i in range(7)] + [m[r0 + 6][c0 + i] for i in range(7)]
                self.assertEqual(ring, [1] * 14)
                self.assertEqual(m[r0 + 3][c0 + 3], 1)
            self.assertEqual([m[6][i] for i in range(8, n - 8)], [int(i % 2 == 0) for i in range(8, n - 8)])
            self.assertEqual(m[n - 8][8], 1)

    def test_utf8_payload(self):
        self.assertEqual(len(vq.encode("中文链接")), 21)  # 12 bytes


class TestPng(unittest.TestCase):
    def test_modules_are_whole_squares(self):
        d = Path(tempfile.mkdtemp())
        m = vq.encode("hello")
        side = vq.render(m, d / "q.png", 3, border=2, fg=(10, 20, 30), bg=(250, 240, 230))
        w, h, raw = read_png(d / "q.png")
        self.assertEqual((w, h, side), ((21 + 4) * 3,) * 3)
        stride = 1 + w * 3

        def px(x, y):
            o = y * stride + 1 + x * 3
            return tuple(raw[o:o + 3])
        self.assertEqual(px(0, 0), (250, 240, 230))  # quiet zone
        for (r, c) in ((0, 0), (3, 3), (0, 6), (1, 1)):
            want = (10, 20, 30) if m[r][c] else (250, 240, 230)
            for dy in range(3):
                for dx in range(3):
                    self.assertEqual(px((c + 2) * 3 + dx, (r + 2) * 3 + dy), want)

    def test_bad_input(self):
        with self.assertRaises(vq.VideoError):
            vq.hex_rgb("fff")
        with self.assertRaises(vq.VideoError):
            vq.render([[1]], Path(tempfile.mkdtemp()) / "q.png", 0)

    def test_fit_without_verify(self):
        d = Path(tempfile.mkdtemp())
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(vq.main(["https://example.com", "--out", str(d / "q.png"), "--fit", "300", "--no-verify"]), 0)
            self.assertEqual(vq.main(["x", "--out", str(d / "q.png"), "--fit", "10", "--no-verify"]), 1)
        w, h, _ = read_png(d / "q.png")
        self.assertEqual(w, (25 + 8) * (300 // 33))


@unittest.skipUnless(cv2_available(), "OpenCV 不在 uv 缓存里（离线），跳过解码往返")
class TestRoundTrip(unittest.TestCase):
    def test_decodes_back(self):
        d = Path(tempfile.mkdtemp())
        texts = ["https://example.com/", "中文 https://example.com/页面?a=1&b=2",
                 "https://example.com/" + "abcdefghij" * 9, "https://example.com/" + "k" * 155]
        for i, text in enumerate(texts):
            p = subprocess.run(["uv", "run", "--quiet", str(TOOLS / "video_qr.py"), text, "--out", str(d / f"{i}.png"),
                                "--scale", "8"], capture_output=True, text=True, env=OFFLINE, timeout=300)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("解码一致", p.stdout)


if __name__ == "__main__":
    unittest.main()
