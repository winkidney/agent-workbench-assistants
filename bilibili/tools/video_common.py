"""Shared helpers for the video_* scripts: the [video] table of config.toml,
ffmpeg/ffprobe calls, EBU R128 measurements, subtitle punctuation, pixel
fonts, and OpenCV loaded only when a check needs it.

Standard library only at import time: Pillow is imported inside the pixel
font helpers (the scripts that draw declare it), OpenCV through need_cv2().
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tomllib
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
CV2_FLAG = "VIDEO_TOOLS_WITH_CV2"


class VideoError(Exception):
    """A problem to report in one line (missing input, bad spec, ffmpeg failed)."""


# --- config ---------------------------------------------------------------

def load_video_config(path: Path | None = None) -> dict:
    """The [video] table of config.toml, or {} when there is no config."""
    p = path or HERE / "config.toml"
    if not p.is_file():
        return {}
    with open(p, "rb") as f:
        return tomllib.load(f).get("video", {}) or {}


def pick(cli, cfg: dict, key: str, default=None):
    """A command-line value wins, then config.toml, then the default."""
    if cli is not None:
        return cli
    v = cfg.get(key)
    return default if v in (None, "") else v


def expand(p: str | Path | None) -> Path | None:
    return Path(os.path.expanduser(str(p))) if p not in (None, "") else None


# --- ffmpeg ---------------------------------------------------------------

def have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    """Run a command; a failure becomes a VideoError with ffmpeg's last lines."""
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    try:
        p = subprocess.run(cmd, **kw)
    except FileNotFoundError:
        raise VideoError(f"找不到 {cmd[0]}：请先安装 ffmpeg") from None
    if p.returncode != 0:
        tail = "\n".join((p.stderr or "").strip().splitlines()[-6:]) if isinstance(p.stderr, str) else ""
        raise VideoError(f"{Path(cmd[0]).name} 失败（{p.returncode}）：{tail}")
    return p


def probe(path: Path) -> dict:
    p = run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters",
             "-print_format", "json", str(path)])
    return json.loads(p.stdout)


def stream(info: dict, kind: str) -> dict | None:
    return next((s for s in info.get("streams", []) if s.get("codec_type") == kind), None)


def duration(path: Path) -> float:
    return float(probe(path)["format"]["duration"])


def rate(value: str | None) -> float:
    """'60/1' or '30000/1001' as a number (0 when unknown)."""
    try:
        return float(Fraction(value)) if value and value != "0/0" else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def count_frames(path: Path) -> int:
    p = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
             "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)])
    return int(p.stdout.strip().split(",")[0])


def parse_ebur128(stderr: str) -> dict:
    """Integrated loudness, range and true peak from ffmpeg's ebur128 summary."""
    summary = stderr[stderr.rfind("Summary:"):]
    out = {}
    for key, pat in (("lufs", r"I:\s*(-?[\d.]+|-inf)\s*LUFS"), ("lra", r"LRA:\s*(-?[\d.]+)\s*LU"),
                     ("tp", r"Peak:\s*(-?[\d.]+|-inf)\s*dBFS")):
        m = re.search(pat, summary)
        if m:
            out[key] = -math.inf if m.group(1) == "-inf" else float(m.group(1))
    if "lufs" not in out:
        raise VideoError("读不到 ebur128 的响度结果")
    return out


def loudness(path: Path, stream_spec: str | None = None, start: float = 0.0, length: float | None = None) -> dict:
    """EBU R128 of a file's audio: {"lufs", "lra", "tp"} (tp is the true peak, dBTP)."""
    cmd = ["ffmpeg", "-hide_banner", "-nostats"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    if length:
        cmd += ["-t", f"{length:.3f}"]
    cmd += ["-i", str(path)]
    if stream_spec:
        cmd += ["-map", stream_spec]
    cmd += ["-af", "ebur128=peak=true", "-f", "null", "-"]
    return parse_ebur128(run(cmd).stderr)


# --- subtitles ------------------------------------------------------------

CJK_PUNCT = "，。、：；！？（）【】《》「」『』“”‘’…—～·〈〉"
ASCII_PUNCT = ",;:!?\"'()[]{}"
# A run of '.' or '-' stays when it joins letters or digits (example.com,
# file-name.mp4, v1.2.3) or starts a word at a space (.png, -16); "://" and a
# ':' between digits (10:30) stay too.
_KEEP = re.compile(r"(?<=[A-Za-z0-9])[.\-]+(?=[A-Za-z0-9])|(?:(?<=\s)|^)[.\-]+(?=[A-Za-z0-9])"
                   r"|(?<=[A-Za-z])://|(?<=\d):(?=\d)")
_DROP = re.compile("[" + re.escape(CJK_PUNCT + ASCII_PUNCT) + r".\-]")


def strip_punct(text: str) -> str:
    """Subtitle text without punctuation: each pause becomes a space, kept
    marks in domains, file names and version numbers stay."""
    keep = {m.start() + i for m in _KEEP.finditer(text) for i in range(len(m.group()))}
    s = "".join(" " if i not in keep and _DROP.match(ch) else ch for i, ch in enumerate(text))
    return re.sub(r"\s+", " ", s).strip()


def punct_left(text: str) -> list[str]:
    """Punctuation strip_punct would remove from text (an empty list: clean)."""
    keep = {m.start() + i for m in _KEEP.finditer(text) for i in range(len(m.group()))}
    return [ch for i, ch in enumerate(text) if i not in keep and _DROP.match(ch)]


def width_units(s: str) -> float:
    """Rough width of a subtitle row: an ASCII character is about half a CJK one."""
    return sum(0.55 if ord(c) < 128 else 1.0 for c in s)


BREAKS = set("，。、：；！？,.;:!? ")


def wrap(text: str, max_units: float) -> list[str]:
    """Rows of at most max_units, broken at a pause (punctuation or space)
    in the second half of a row when there is one."""
    if width_units(text) <= max_units:
        return [text]
    rows: list[str] = []
    seps: list[str] = []  # what each break removed: " " at a space, "" elsewhere
    cur, last = "", -1
    for ch in text:
        cur += ch
        if ch in BREAKS:
            last = len(cur)
        if width_units(cur) > max_units:
            cut = last if last > max(2, len(cur) // 2) else len(cur) - 1
            head, cur = cur[:cut], cur[cut:]
            seps.append(" " if head[-1:].isspace() or cur[:1].isspace() else "")
            rows.append(head.strip())
            cur = cur.lstrip()
            last = -1
            for i, c in enumerate(cur):
                if c in BREAKS:
                    last = i + 1
    if cur.strip():
        rows.append(cur.strip())
    if len(rows) >= 2 and width_units(rows[-1]) <= 4.0:
        # A short last row goes back onto the one before, rejoined as the
        # text had it: a space only where the break took one out.
        merged = rows[-2] + seps[len(rows) - 2] + rows[-1]
        if width_units(merged) <= max_units + 3.0:
            rows[-2:] = [merged]
    return [r for r in rows if r]


def subtitle_texts(path: Path) -> list[str]:
    """The text rows of an .srt or .ass file."""
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".ass":
        rows = []
        for line in text.splitlines():
            if line.startswith("Dialogue:"):
                body = line.split(",", 9)[9]
                body = re.sub(r"\{[^}]*\}", "", body)
                rows += [r for r in re.split(r"\\[Nn]", body) if r]
        return rows
    return [ln.strip() for ln in text.splitlines()
            if ln.strip() and not ln.strip().isdigit() and "-->" not in ln]


# --- pixel fonts (Pillow) -------------------------------------------------

def load_font(path: Path | None, size: int):
    """A TrueType font at its native pixel size, or Pillow's built-in font
    (ASCII only) when no path is given."""
    from PIL import ImageFont
    if path is None:
        return ImageFont.load_default()
    if not path.is_file():
        raise VideoError(f"找不到字体 {path}")
    return ImageFont.truetype(str(path), size)


def missing_glyphs(font, strings) -> list[str]:
    """Characters the font draws as its 'missing' glyph (the one it draws for
    U+10FFFF), whitespace aside."""
    unknown = font.getmask(chr(0x10FFFF))
    sig = (unknown.size, bytes(unknown))
    chars = sorted({ch for s in strings for ch in s if not ch.isspace()})
    return [ch for ch in chars if (font.getmask(ch).size, bytes(font.getmask(ch))) == sig]


def pixel_mask(font, text: str, factor: int):
    """Text drawn without anti-aliasing at the font's native size, then
    enlarged by a whole number with nearest neighbour: crisp pixels."""
    from PIL import Image, ImageDraw
    box = font.getbbox(text) if text.strip() else (0, 0, 1, 1)
    w = max(1, math.ceil(font.getlength(text))) if hasattr(font, "getlength") else max(1, box[2])
    h = max(1, box[3] - box[1])
    im = Image.new("1", (w, h), 0)
    if text.strip():
        d = ImageDraw.Draw(im)
        d.fontmode = "1"
        d.text((0, -box[1]), text, font=font, fill=1)
    return im.convert("L").resize((w * factor, h * factor), Image.Resampling.NEAREST)


# --- OpenCV, only when a check needs it -----------------------------------

def find_uv(home: Path | None = None) -> str | None:
    """uv on PATH, or where its installer puts it (~/.local/bin/uv): a
    routine or a minimal shell may not have that folder on PATH."""
    found = shutil.which("uv")
    if found:
        return found
    p = (home or Path.home()) / ".local" / "bin" / "uv"
    return str(p) if p.is_file() and os.access(p, os.X_OK) else None


def need_cv2():
    """OpenCV, imported on demand. When this environment lacks it, run the
    same command again through `uv run --with opencv-python-headless`, so
    the scripts themselves need no OpenCV unless a QR code is decoded."""
    try:
        import cv2
        return cv2
    except ImportError:
        pass
    uv = find_uv()
    if os.environ.get(CV2_FLAG) or not uv:
        raise VideoError("缺少 OpenCV：用 `uv run --with opencv-python-headless <脚本> …` 运行，或加 --no-verify 跳过解码校验")
    env = dict(os.environ, **{CV2_FLAG: "1"})
    print("解码校验要用 OpenCV：经 uv 临时装入（第一次会下载）…", file=sys.stderr)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(uv, [uv, "run", "--quiet", "--with", "opencv-python-headless", sys.argv[0], *sys.argv[1:]], env)


def decode_qr(cv2, path: Path) -> dict:
    """Decode a QR code in an image at full size and at half size, as a
    small preview would show it. {"full": text, "half": text}."""
    img = cv2.imread(str(path))
    if img is None:
        raise VideoError(f"读不了图片 {path}")
    # The classic detector misses some dense codes (versions 8–9) that the
    # ArUco-based one reads, so a miss is tried again with the second.
    dets = [cv2.QRCodeDetector()] + ([cv2.QRCodeDetectorAruco()] if hasattr(cv2, "QRCodeDetectorAruco") else [])

    def read(im) -> str:
        for det in dets:
            text = det.detectAndDecode(im)[0]
            if text:
                return text
        return ""
    return {"full": read(img), "half": read(cv2.resize(img, (0, 0), fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA))}
