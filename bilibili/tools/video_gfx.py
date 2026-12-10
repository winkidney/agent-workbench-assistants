#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy", "pillow"]
# ///
"""Pixel-style graphics for a video: font check, crisp enlarging, a
"minutes later" card and a cover.

  uv run tools/video_gfx.py audit  --font F [--font-size 12] [--text S …] [--file F …]
  uv run tools/video_gfx.py upscale IN OUT (--factor N | --to WxH)
  uv run tools/video_gfx.py card   --out later.mp4 [--text "数分钟后……"] [--sub "…"] [--seconds 1.6]
  uv run tools/video_gfx.py cover  --out cover.png --title "大字" [--sub "…"] [--badge "P3"] [--bg IMG]
                                   [--sizes 1920x1080,1440x1080] [--no-outline]

- audit: the characters the font lacks (drawn as its "missing" glyph), in
  the texts or files given (a .json file: all its strings, so a narration
  list or timeline can be checked at once). Exit code 1 when any are missing.
- upscale: an image or a video enlarged by a whole number, nearest
  neighbour, so pixel art stays sharp; `--to` must be a whole multiple.
- card: a short silent clip for a time skip: a dithered background, a
  framed card, the text (trailing "…" blink), an optional second line.
  A .png --out writes one still instead.
- cover: big pixel title with outline (`--no-outline`: none) and shadow, optional line below and
  corner badge, over an image (cropped to fill) or a dithered background.
  Text stays inside the centre 4:3 area so the 4:3 crop keeps it. One PNG
  per size, `<out>-<W>x<H>.png`, plus `<out>-thumb.png` at feed size
  (320×180) to judge whether it still reads small.

Text is drawn with a pixel font at its native size (`--font`, or
`pixel_font` / `pixel_font_size` in config.toml's [video]) and enlarged
by whole numbers. Without a font, Pillow's built-in one (ASCII only) is
used. Colours: --bg-top, --bg-bottom, --ink, --accent, --sub-color, --shade
as RRGGBB.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from video_common import (VideoError, expand, load_font, load_video_config, missing_glyphs, pick,  # noqa: E402
                          pixel_mask, run)

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
BAYER4 = [[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]]
COLORS = {"bg_top": "0b0a14", "bg_bottom": "1c1834", "ink": "f8fafc", "accent": "ffd166",
          "sub_color": "38bdf8", "shade": "07070e", "card": "131526"}


def rgb(s: str) -> tuple[int, int, int]:
    s = s.lstrip("#")
    if len(s) != 6:
        raise VideoError(f"颜色要写成 RRGGBB：{s}")
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def wh(s: str) -> tuple[int, int]:
    try:
        w, h = (int(v) for v in s.lower().split("x"))
        return w, h
    except ValueError:
        raise VideoError(f"尺寸要写成 宽x高：{s}") from None


def strings_in(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() != ".json":
        return [text]
    out = []

    def walk(v):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(json.loads(text))
    return out


def dither_bg(w: int, h: int, top, bottom, levels: int = 7, step: int = 4):
    """A vertical gradient in a few flat colours, ordered (Bayer) dithering
    between them, drawn at 1/step size and enlarged: visible pixels."""
    import numpy as np
    from PIL import Image
    sw, sh = max(1, w // step), max(1, h // step)
    y = np.linspace(0.0, 1.0, sh, dtype=np.float32)[:, None]
    b = np.tile(np.array(BAYER4, np.float32) / 16.0, (sh // 4 + 1, sw // 4 + 1))[:sh, :sw]
    lv = np.minimum(levels - 1, (y * (levels - 1) + b).astype(int))
    pal = np.array([[int(top[c] + (bottom[c] - top[c]) * k / (levels - 1)) for c in range(3)]
                    for k in range(levels)], np.uint8)
    return Image.fromarray(pal[lv]).resize((w, h), Image.Resampling.NEAREST)


def draw_text(im, font, text: str, factor: int, xy, color, shade=None, outline: bool = False) -> tuple[int, int]:
    """Pixel text at xy (top left); a shade colour gives a drop shadow, and
    with outline=True a ring around the letters too."""
    from PIL import ImageFilter
    m = pixel_mask(font, text, factor)
    x, y = int(xy[0]), int(xy[1])
    if shade is not None:
        step = max(1, factor // 2)
        if outline:
            ring = m.filter(ImageFilter.MaxFilter(2 * step + 1))
            im.paste(shade, (x + step, y + step), ring)
            im.paste(shade, (x, y), ring)
        else:
            im.paste(shade, (x + step, y + step), m)
    im.paste(color, (x, y), m)
    return m.size


def fit_factor(font, text: str, max_w: int, max_h: int, cap: int = 64) -> int:
    """The largest whole enlargement that keeps text within max_w × max_h."""
    base = pixel_mask(font, text, 1)
    return max(1, min(cap, max_w // max(1, base.width), max_h // max(1, base.height)))


def check_glyphs(font, texts: list[str]) -> None:
    miss = missing_glyphs(font, texts)
    if miss:
        raise VideoError(f"字体缺字：{''.join(miss)}")


# --- commands -------------------------------------------------------------

def cmd_audit(font, texts: list[str]) -> tuple[bool, str]:
    miss = missing_glyphs(font, texts)
    chars = len({c for t in texts for c in t if not c.isspace()})
    if miss:
        return False, f"缺 {len(miss)} 个字（共 {chars} 个不同字符）：{''.join(miss)}"
    return True, f"{chars} 个不同字符都有字形"


def cmd_upscale(src: Path, dst: Path, factor: int | None, to: tuple[int, int] | None) -> str:
    image = src.suffix.lower() in IMAGE_EXT
    if image:
        from PIL import Image
        with Image.open(src) as f:
            im = f.copy()
        w, h = im.size
    else:
        p = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                 "-of", "csv=p=0", str(src)])
        w, h = (int(v) for v in p.stdout.strip().split(",")[:2])
    if to:
        if to[0] % w or to[1] % h or to[0] // w != to[1] // h:
            raise VideoError(f"{w}x{h} 放大到 {to[0]}x{to[1]} 不是整数倍（可用 {max(1, min(to[0] // w, to[1] // h))} 倍再加边）")
        factor = to[0] // w
    if not factor or factor < 1:
        raise VideoError("要给 --factor N（N≥1）或 --to 宽x高")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if image:
        im.resize((w * factor, h * factor), Image.Resampling.NEAREST).save(dst)
    else:
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
             "-vf", f"scale=iw*{factor}:ih*{factor}:flags=neighbor", "-c:a", "copy", str(dst)])
    return f"{w}x{h} → {w * factor}x{h * factor}（{factor} 倍，最近邻）：{dst}"


def card_frames(size, font, text: str, sub: str, col: dict, factor: int | None):
    """The card's distinct frames: one per state of the blinking dots."""
    from PIL import ImageDraw
    w, h = size
    bg = dither_bg(w, h, col["bg_top"], col["bg_bottom"])
    stem = text.rstrip("…")
    states = [stem + "…", stem + "……"] if text.endswith("…") else [text]
    native_h = pixel_mask(font, "国A", 1).height
    tf = factor or max(1, round(h * 0.067 / native_h))
    sf = max(1, tf // 2)
    frames = []
    widest = max(pixel_mask(font, s, tf).width for s in states)
    sub_w = pixel_mask(font, sub, sf).width if sub else 0
    cw = max(widest, sub_w) + 2 * round(w * 0.06)
    th = native_h * tf + (native_h * sf + round(h * 0.04) if sub else 0)
    ch = th + 2 * round(h * 0.08)
    x0, y0 = (w - cw) // 2, (h - ch) // 2
    bw = max(2, round(h / 270))
    for s in states:
        im = bg.copy()
        d = ImageDraw.Draw(im)
        d.rectangle((x0 + 2 * bw, y0 + 2 * bw, x0 + cw + 2 * bw, y0 + ch + 2 * bw), fill=col["shade"])
        d.rectangle((x0, y0, x0 + cw, y0 + ch), fill=col["card"], outline=col["accent"], width=bw)
        tw = pixel_mask(font, s, tf).width
        ty = y0 + round(h * 0.08)
        # The stem stays put while the dots blink: align on the widest state.
        draw_text(im, font, s, tf, ((w - widest) // 2 + (0 if len(states) > 1 else (widest - tw) // 2), ty),
                  col["accent"], col["shade"])
        if sub:
            draw_text(im, font, sub, sf, ((w - sub_w) // 2, ty + native_h * tf + round(h * 0.04)),
                      col["sub_color"], col["shade"])
        frames.append(im)
    return frames


def cmd_card(out: Path, size, fps: int, seconds: float, font, text: str, sub: str, col: dict,
             factor: int | None) -> str:
    check_glyphs(font, [text, sub])
    frames = card_frames(size, font, text, sub, col, factor)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix.lower() in IMAGE_EXT:
        frames[-1].save(out)
        return f"转场卡（静帧）：{out}"
    n = max(1, round(seconds * fps))
    blink = max(1, round(fps * 0.37))
    proc = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo",
                             "-pix_fmt", "rgb24", "-s", f"{size[0]}x{size[1]}", "-r", str(fps), "-i", "-",
                             "-c:v", "libx264", "-preset", "fast", "-crf", "12", "-pix_fmt", "yuv420p", str(out)],
                            stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    raw = [f.convert("RGB").tobytes() for f in frames]
    try:
        for i in range(n):
            proc.stdin.write(raw[(i // blink) % len(raw)])
        proc.stdin.close()
    except BrokenPipeError:
        pass
    err = proc.stderr.read().decode(errors="replace")
    proc.stderr.close()
    if proc.wait() != 0:
        raise VideoError("ffmpeg 编码转场卡失败：" + err[-300:])
    return f"转场卡 {seconds:g} 秒 / {n} 帧 @ {fps} fps：{out}"


def cover_image(size, font, title: str, sub: str, badge: str, bg_path: Path | None, col: dict,
                outline: bool = True):
    from PIL import Image, ImageDraw, ImageOps
    w, h = size
    if bg_path:
        with Image.open(bg_path) as f:
            im = ImageOps.fit(f.convert("RGB"), (w, h), Image.Resampling.LANCZOS)
    else:
        im = dither_bg(w, h, col["bg_top"], col["bg_bottom"])
    safe_w = min(w, round(h * 4 / 3))  # what a 4:3 crop keeps
    sx = (w - safe_w) // 2
    pad = round(h * 0.06)
    tf = fit_factor(font, title, safe_w - 2 * pad, round(h * 0.26))
    tm = pixel_mask(font, title, tf)
    sf = fit_factor(font, sub, safe_w - 2 * pad, round(h * 0.08)) if sub else 0
    sm = pixel_mask(font, sub, sf) if sub else None
    gap = round(h * 0.035)
    block = tm.height + (gap + sm.height if sm else 0)
    ty = h - pad - round(h * 0.06) - block
    draw_text(im, font, title, tf, ((w - tm.width) // 2, ty), col["ink"], col["shade"], outline=outline)
    if sm:
        draw_text(im, font, sub, sf, ((w - sm.width) // 2, ty + tm.height + gap), col["sub_color"], col["shade"],
                  outline=outline)
    if badge:
        bf = fit_factor(font, badge, safe_w // 3, round(h * 0.07))
        bm = pixel_mask(font, badge, bf)
        px, py = round(bf * 4), round(bf * 2.5)
        bx, by = sx + pad, pad
        d = ImageDraw.Draw(im)
        d.rectangle((bx + bf, by + bf, bx + bm.width + 2 * px + bf, by + bm.height + 2 * py + bf), fill=col["shade"])
        d.rectangle((bx, by, bx + bm.width + 2 * px, by + bm.height + 2 * py), fill=col["accent"])
        im.paste(col["shade"], (bx + px, by + py), bm)
    return im


def cmd_cover(out: Path, sizes, font, title: str, sub: str, badge: str, bg: Path | None, col: dict,
              outline: bool = True) -> str:
    from PIL import Image
    check_glyphs(font, [title, sub, badge])
    if bg and not bg.is_file():
        raise VideoError(f"找不到背景图 {bg}")
    out.parent.mkdir(parents=True, exist_ok=True)
    written = []
    for i, size in enumerate(sizes):
        im = cover_image(size, font, title, sub, badge, bg, col, outline)
        p = out.with_name(f"{out.stem}-{size[0]}x{size[1]}{out.suffix or '.png'}")
        im.save(p)
        written.append(p)
        if i == 0:
            t = out.with_name(f"{out.stem}-thumb{out.suffix or '.png'}")
            im.resize((320, round(320 * size[1] / size[0])), Image.Resampling.LANCZOS).save(t)
            written.append(t)
    return "封面：" + "，".join(str(p) for p in written)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def font_args(p):
        p.add_argument("--font", help="pixel font TTF/OTF (default: pixel_font in config.toml)")
        p.add_argument("--font-size", type=int, help="its native pixel size (default 12)")
        p.add_argument("--config", type=Path)

    def color_args(p):
        for k, v in COLORS.items():
            p.add_argument("--" + k.replace("_", "-"), default=v, help=f"RRGGBB (default {v})")

    a = sub.add_parser("audit", help="characters the font lacks")
    font_args(a)
    a.add_argument("--text", action="append", default=[])
    a.add_argument("--file", type=Path, action="append", default=[])
    u = sub.add_parser("upscale", help="enlarge by a whole number, nearest neighbour")
    u.add_argument("src", type=Path)
    u.add_argument("dst", type=Path)
    u.add_argument("--factor", type=int)
    u.add_argument("--to")
    c = sub.add_parser("card", help='a "minutes later" card')
    font_args(c)
    color_args(c)
    c.add_argument("--out", type=Path, required=True)
    c.add_argument("--text", default="数分钟后……")
    c.add_argument("--sub", default="")
    c.add_argument("--seconds", type=float, default=1.6)
    c.add_argument("--size", default="1920x1080")
    c.add_argument("--fps", type=int, default=60)
    c.add_argument("--scale", type=int, help="enlargement of the main text (default: about 7%% of the height)")
    v = sub.add_parser("cover", help="a pixel cover")
    font_args(v)
    color_args(v)
    v.add_argument("--out", type=Path, required=True)
    v.add_argument("--title", required=True)
    v.add_argument("--sub", default="")
    v.add_argument("--badge", default="")
    v.add_argument("--bg", type=Path)
    v.add_argument("--sizes", default="1920x1080,1440x1080")
    v.add_argument("--no-outline", action="store_true", help="drop shadow only, no ring around the letters")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "upscale":
            print(cmd_upscale(args.src, args.dst, args.factor, wh(args.to) if args.to else None))
            return 0
        cfg = load_video_config(args.config)
        path = expand(pick(args.font, cfg, "pixel_font"))
        font = load_font(path, int(pick(args.font_size, cfg, "pixel_font_size", 12)))
        if args.cmd == "audit":
            texts = list(args.text) + [s for f in args.file for s in strings_in(f)]
            if not texts:
                raise VideoError("要给 --text 或 --file")
            ok, msg = cmd_audit(font, texts)
            print(msg)
            return 0 if ok else 1
        col = {k: rgb(getattr(args, k)) for k in COLORS}
        if args.cmd == "card":
            print(cmd_card(args.out, wh(args.size), args.fps, args.seconds, font, args.text, args.sub, col, args.scale))
        else:
            sizes = [wh(s) for s in args.sizes.split(",") if s.strip()]
            print(cmd_cover(args.out, sizes, font, args.title, args.sub, args.badge, args.bg, col,
                            not args.no_outline))
    except (VideoError, OSError, json.JSONDecodeError) as e:
        print(f"video_gfx: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
