#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for video_verify (no network, no real video): uv run tools/test_video_verify.py

The checks run on a few seconds of synthetic video made with ffmpeg
(skipped without ffmpeg). The QR check runs the command through uv with
OpenCV, offline; it is skipped when uv has no OpenCV in its cache.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import video_common as vc  # noqa: E402
import video_qr as vq  # noqa: E402
import video_verify as vv  # noqa: E402

TOOLS = Path(__file__).resolve().parent
FFMPEG = vc.have_ffmpeg()
OFFLINE = dict(os.environ, UV_OFFLINE="1")
URL = "https://example.com/get"


def cv2_available() -> bool:
    if not shutil.which("uv"):
        return False
    p = subprocess.run(["uv", "run", "--quiet", "--with", "opencv-python-headless", "python", "-c", "import cv2"],
                       capture_output=True, env=OFFLINE, timeout=300)
    return p.returncode == 0


class TestParts(unittest.TestCase):
    def test_parse_qr(self):
        self.assertEqual(vv.parse_qr("12.5=https://a.b/c=d"), (12.5, "https://a.b/c=d"))
        self.assertEqual(vv.parse_qr("-2="), (-2.0, ""))
        with self.assertRaises(vv.VideoError):
            vv.parse_qr("end=x")

    def test_subtitle_scan(self):
        d = Path(tempfile.mkdtemp())
        p = d / "s.srt"
        p.write_text("1\n00:00:00,000 --> 00:00:01,000\n打开 example.com 下载 v1.2\n\n"
                     "2\n00:00:01,000 --> 00:00:02,000\n还有逗号，没删\n", encoding="utf-8")
        rep = vv.Report()
        vv.check_subs(rep, p, no_punct=True)
        self.assertFalse(rep.ok)
        self.assertIn("1 行有标点", rep.items[0]["detail"])
        self.assertIn("，", rep.items[0]["detail"])
        rep = vv.Report()
        vv.check_subs(rep, p, no_punct=False)
        self.assertTrue(rep.ok)

    def test_report(self):
        rep = vv.Report()
        rep.add("a", True, "fine")
        rep.add("b", False, "bad")
        self.assertFalse(rep.ok)
        self.assertEqual(rep.text(), "PASS  a: fine\nFAIL  b: bad")


@unittest.skipUnless(FFMPEG, "ffmpeg 不可用，跳过实际校验")
class TestVerify(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d = cls.d = Path(tempfile.mkdtemp())
        vq.render(vq.encode(URL), d / "qr.png", 8)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=white:size=640x360:rate=30",
                        "-i", str(d / "qr.png"), "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                        "-filter_complex", "[0:v][1:v]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v];"
                                           "[2:a]loudnorm=I=-16:TP=-2,aresample=48000[a]",
                        "-map", "[v]", "-map", "[a]", "-t", "3", "-c:v", "libx264", "-c:a", "aac", "-ac", "2",
                        str(d / "v.mp4")], check=True)
        (d / "tl.json").write_text(json.dumps({"size": [640, 360], "fps": 30, "total": 3.0}), encoding="utf-8")

    def verify(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = vv.main([str(self.d / "v.mp4"), "--evidence", str(self.d / "ev"), *args])
        return code, buf.getvalue()

    def test_all_pass(self):
        code, log = self.verify("--timeline", str(self.d / "tl.json"), "--channels", "2", "--frames", "0.5,2", "--black")
        self.assertEqual(code, 0, log)
        for name in ("分辨率", "帧率", "时长", "音画同长", "响度", "峰值", "黑场"):
            self.assertIn(f"PASS  {name}", log)
        report = json.loads((self.d / "ev" / "verify-report.json").read_text(encoding="utf-8"))
        self.assertTrue(report["pass"])
        self.assertTrue((self.d / "ev" / "frame-2.00.png").is_file())

    def test_failures(self):
        code, log = self.verify("--size", "1920x1080", "--fps", "60", "--lufs", "-23", "--lufs-tol", "0.5")
        self.assertEqual(code, 1)
        for name in ("分辨率", "帧率", "响度"):
            self.assertIn(f"FAIL  {name}", log)
        self.assertFalse(json.loads((self.d / "ev" / "verify-report.json").read_text(encoding="utf-8"))["pass"])

    @unittest.skipUnless(cv2_available(), "OpenCV 不在 uv 缓存里（离线），跳过二维码解码")
    def test_qr_in_frame(self):
        def run(*qr):
            return subprocess.run(["uv", "run", "--quiet", str(TOOLS / "video_verify.py"), str(self.d / "v.mp4"),
                                   "--evidence", str(self.d / "evq"), *qr], capture_output=True, text=True,
                                  env=OFFLINE, timeout=300)
        p = run("--qr", f"1.5={URL}", "--qr=-0.5=")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("PASS  二维码 @1.50s", p.stdout)
        self.assertIn("PASS  二维码 @2.", p.stdout)
        p = run("--qr", "1.5=https://example.com/other")
        self.assertEqual(p.returncode, 1)
        self.assertIn("FAIL  二维码", p.stdout)


if __name__ == "__main__":
    unittest.main()
