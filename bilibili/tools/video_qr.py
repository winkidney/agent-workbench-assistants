#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""A QR code for a video frame or cover, crisp at any size, checked by decoding it.

  uv run tools/video_qr.py TEXT --out qr.png [--scale 12 | --fit 420] [--border 4]
                           [--fg 000000 --bg ffffff] [--no-verify]

The code is made here with the standard library only (ISO/IEC 18004, byte
mode, error correction level M, versions 1–9: up to 180 bytes, enough for a
link). Each module becomes a square of `--scale` pixels (nearest neighbour,
no blur), or the largest whole scale that fits `--fit` pixels. A quiet zone
of `--border` modules (4 by the standard) stays around it.

Then OpenCV reads the PNG back, full size and half size (as a small preview
shows it), and both must give TEXT exactly; otherwise the exit code is 1.
OpenCV is needed only for this check: without it in the environment the
command runs itself again with `uv run --with opencv-python-headless`.
`--no-verify` skips the check.
"""

from __future__ import annotations

import argparse
import struct
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from video_common import VideoError, decode_qr, need_cv2  # noqa: E402

# GF(256) with the primitive polynomial 0x11D.
GF_EXP = [0] * 512
GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    GF_EXP[_i] = _x
    GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    GF_EXP[_i] = GF_EXP[_i - 255]

# Level M: version -> (data codewords, EC codewords per block,
# [(blocks, data codewords per block), ...], alignment pattern centres).
SPECS_M = {
    1: (16, 10, [(1, 16)], []),
    2: (28, 16, [(1, 28)], [6, 18]),
    3: (44, 26, [(1, 44)], [6, 22]),
    4: (64, 18, [(2, 32)], [6, 26]),
    5: (86, 24, [(2, 43)], [6, 30]),
    6: (108, 16, [(4, 27)], [6, 34]),
    7: (124, 18, [(4, 31)], [6, 22, 38]),
    8: (154, 22, [(2, 38), (2, 39)], [6, 24, 42]),
    9: (182, 22, [(3, 36), (2, 37)], [6, 26, 46]),
}
ECL_M = 0b00
MASKS = [
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
]


def gf_mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else GF_EXP[GF_LOG[a] + GF_LOG[b]]


def rs_remainder(data: list[int], degree: int) -> list[int]:
    gen = [1]
    for i in range(degree):
        nxt = [0] * (len(gen) + 1)
        for j, coef in enumerate(gen):
            nxt[j] ^= coef
            nxt[j + 1] ^= gf_mul(coef, GF_EXP[i])
        gen = nxt
    res = list(data) + [0] * degree
    for i in range(len(data)):
        factor = res[i]
        if factor:
            for j, g in enumerate(gen):
                res[i + j] ^= gf_mul(g, factor)
    return res[len(data):]


def format_bits(mask: int, ecl: int = ECL_M) -> int:
    data = (ecl << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def version_bits(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | rem


def codewords(raw: bytes, version: int) -> list[int]:
    data_cw, ec_cw, groups, _ = SPECS_M[version]
    bits: list[int] = []

    def push(val: int, width: int) -> None:
        bits.extend((val >> s) & 1 for s in range(width - 1, -1, -1))

    push(0b0100, 4)  # byte mode
    push(len(raw), 8)  # versions 1–9: an 8-bit count
    for b in raw:
        push(b, 8)
    push(0, min(4, data_cw * 8 - len(bits)))
    bits.extend([0] * (-len(bits) % 8))
    cws = [sum(bits[i + k] << (7 - k) for k in range(8)) for i in range(0, len(bits), 8)]
    pad = [0xEC, 0x11]
    while len(cws) < data_cw:
        cws.append(pad[(len(cws) - len(bits) // 8) % 2])
    blocks, pos = [], 0
    for count, length in groups:
        for _ in range(count):
            blocks.append(cws[pos:pos + length])
            pos += length
    ecs = [rs_remainder(b, ec_cw) for b in blocks]
    out = [b[i] for i in range(max(len(b) for b in blocks)) for b in blocks if i < len(b)]
    return out + [e[i] for i in range(ec_cw) for e in ecs]


def penalty(m: list[list[int]]) -> int:
    n = len(m)
    score = 0
    cols = [list(col) for col in zip(*m)]
    finder = ([1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0], [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1])
    for line in m + cols:
        run = 1
        for k in range(1, n):
            if line[k] == line[k - 1]:
                run += 1
            else:
                score += run - 2 if run >= 5 else 0
                run = 1
        score += run - 2 if run >= 5 else 0
        for k in range(n - 10):
            if line[k:k + 11] in finder:
                score += 40
    for r in range(n - 1):
        for c in range(n - 1):
            if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    dark, total = sum(map(sum, m)), n * n
    score += ((abs(dark * 20 - total * 10) + total - 1) // total - 1) * 10
    return score


def encode(text: str) -> list[list[int]]:
    """The QR matrix for text (1 = dark), quiet zone not included."""
    raw = text.encode("utf-8")
    version = next((v for v, s in SPECS_M.items() if 12 + 8 * len(raw) <= s[0] * 8), None)
    if version is None:
        raise VideoError(f"内容太长（{len(raw)} 字节）：最多 {SPECS_M[9][0] - 2} 字节")
    align = SPECS_M[version][3]
    n = version * 4 + 17
    mod = [[0] * n for _ in range(n)]
    func = [[False] * n for _ in range(n)]

    def put(r: int, c: int, v: int) -> None:
        mod[r][c] = v
        func[r][c] = True

    for fr, fc in ((0, 0), (0, n - 7), (n - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < n and 0 <= c < n:
                    inside = 0 <= dr <= 6 and 0 <= dc <= 6
                    on = inside and (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))
                    put(r, c, int(on))
    for ar in align:
        for ac in align:
            if (ar, ac) in ((6, 6), (6, n - 7), (n - 7, 6)):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    put(ar + dr, ac + dc, int(max(abs(dr), abs(dc)) != 1))
    for i in range(8, n - 8):
        if not func[6][i]:
            put(6, i, int(i % 2 == 0))
        if not func[i][6]:
            put(i, 6, int(i % 2 == 0))
    put(n - 8, 8, 1)  # the dark module
    for i in range(9):  # format information, written after masking
        func[8][i] = func[i][8] = True
    for i in range(n - 8, n):
        func[8][i] = func[i][8] = True
    if version >= 7:
        vb = version_bits(version)
        for i in range(18):
            bit = (vb >> i) & 1
            a, b = n - 11 + i % 3, i // 3
            put(b, a, bit)
            put(a, b, bit)

    bits = [(cw >> s) & 1 for cw in codewords(raw, version) for s in range(7, -1, -1)]
    i, up, col = 0, True, n - 1
    while col > 0:
        if col == 6:
            col -= 1
        for r in (range(n - 1, -1, -1) if up else range(n)):
            for c in (col, col - 1):
                if not func[r][c]:
                    mod[r][c] = bits[i] if i < len(bits) else 0
                    i += 1
        up = not up
        col -= 2

    best, best_score = None, None
    for mid, fn in enumerate(MASKS):
        cand = [[mod[r][c] ^ int(not func[r][c] and fn(r, c)) for c in range(n)] for r in range(n)]
        fb = format_bits(mid)
        for k in range(15):
            bit = (fb >> k) & 1
            if k < 6:
                cand[k][8] = bit
            elif k < 8:
                cand[k + 1][8] = bit
            else:
                cand[n - 15 + k][8] = bit
            if k < 8:
                cand[8][n - 1 - k] = bit
            elif k == 8:
                cand[8][7] = bit
            else:
                cand[8][14 - k] = bit
        cand[n - 8][8] = 1
        sc = penalty(cand)
        if best_score is None or sc < best_score:
            best, best_score = cand, sc
    return best


def hex_rgb(s: str) -> tuple[int, int, int]:
    s = s.lstrip("#")
    if len(s) != 6:
        raise VideoError(f"颜色要写成 RRGGBB：{s}")
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def write_png(path: Path, rows: list[bytes], width: int, height: int) -> None:
    """An 8-bit RGB PNG from raw rows (standard library only)."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + r for r in rows)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def render(matrix: list[list[int]], out: Path, scale: int, border: int = 4,
           fg=(0, 0, 0), bg=(255, 255, 255)) -> int:
    """Write the code as a PNG, each module scale×scale pixels. Returns the side in pixels."""
    if scale < 1:
        raise VideoError("放大倍数至少是 1")
    n = len(matrix) + 2 * border
    dark, light = bytes(fg) * scale, bytes(bg) * scale
    rows = []
    for r in range(n):
        mr = r - border
        row = b"".join(dark if 0 <= mr < len(matrix) and 0 <= c - border < len(matrix) and matrix[mr][c - border]
                       else light for c in range(n))
        rows.extend([row] * scale)
    write_png(out, rows, n * scale, n * scale)
    return n * scale


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("text", help="what the code says (usually a link)")
    ap.add_argument("--out", type=Path, required=True, help="PNG to write")
    size = ap.add_mutually_exclusive_group()
    size.add_argument("--scale", type=int, help="pixels per module (default 12)")
    size.add_argument("--fit", type=int, help="largest whole scale whose side fits this many pixels")
    ap.add_argument("--border", type=int, default=4, help="quiet zone in modules (default 4)")
    ap.add_argument("--fg", default="000000", help="dark colour RRGGBB")
    ap.add_argument("--bg", default="ffffff", help="light colour RRGGBB")
    ap.add_argument("--no-verify", action="store_true", help="skip the OpenCV round trip")
    args = ap.parse_args(argv)
    try:
        cv2 = None if args.no_verify else need_cv2()
        m = encode(args.text)
        n = len(m) + 2 * args.border
        scale = args.scale or 12
        if args.fit:
            scale = args.fit // n
            if scale < 1:
                raise VideoError(f"{args.fit} 像素放不下 {n} 个模块")
        side = render(m, args.out, scale, args.border, hex_rgb(args.fg), hex_rgb(args.bg))
        line = f"{args.out}: {len(m)}×{len(m)} 模块（版本 {(len(m) - 17) // 4}，纠错 M），{scale} 倍 → {side}×{side} 像素"
        if cv2 is not None:
            got = decode_qr(cv2, args.out)
            if got["full"] != args.text or got["half"] != args.text:
                print(f"{line}\n解码不一致：原尺寸 {got['full']!r}，半尺寸 {got['half']!r}", file=sys.stderr)
                return 1
            line += "，原尺寸和半尺寸解码一致"
        print(line)
    except VideoError as e:
        print(f"video_qr: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
