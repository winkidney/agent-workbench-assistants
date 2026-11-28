#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The channel's history, from the daily snapshots in data/stats/ (no network).

  uv run tools/bili_history.py                 followers and creator-centre totals, day by day
  uv run tools/bili_history.py --video BV…     one video's numbers, day by day
  uv run tools/bili_history.py --csv [DIR]     account.csv and videos.csv (default raw/history/)
  --days N                                     only the last N snapshots (printed series)

Each snapshot is what tools/bili_stats.py saw that day, so a change is
between two snapshots (usually a day apart; a missed day makes it longer).
The CSV files are long tables (one row per day, or per day and video) with
every count and rate, UTF-8 with BOM so spreadsheets open them as such.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bili_common import RAW, fmt_delta  # noqa: E402
from bili_stats import COUNT_FIELDS, FIELDS, RATE_FIELDS, STATS_DIR, delta  # noqa: E402

# Creator-centre totals and yesterday's increments, as the API names them.
TOTAL_FIELDS = ["total_fans", "total_click", "total_like", "total_coin", "total_fav", "total_share", "total_reply", "total_dm"]
INCR_FIELDS = ["incr_fans", "incr_click", "inc_like", "inc_coin", "inc_fav", "inc_share", "incr_reply", "incr_dm"]


def load(folder: Path = STATS_DIR) -> list[dict]:
    """Snapshots oldest first, each with its file's date as "date"; a file
    that is not valid JSON is skipped."""
    out = []
    for p in sorted(folder.glob("*.json")):
        try:
            snap = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            continue
        snap["date"] = p.stem
        out.append(snap)
    return out


def account_rows(snaps: list[dict]) -> list[dict]:
    rows = []
    for s in snaps:
        t = s.get("totals") or {}
        row = {"date": s["date"], "time": stamp(s.get("time")), "follower": (s.get("account") or {}).get("follower")}
        row.update({k: t.get(k) for k in TOTAL_FIELDS + INCR_FIELDS})
        rows.append(row)
    return rows


def video_rows(snaps: list[dict], bvid: str | None = None) -> list[dict]:
    rows = []
    for s in snaps:
        for v in s.get("videos") or []:
            if bvid and v.get("bvid") != bvid:
                continue
            st, r = v.get("stat") or {}, v.get("rates") or {}
            row = {"date": s["date"], "bvid": v.get("bvid"), "title": v.get("title"),
                   "published": stamp(v.get("ptime")), "duration": v.get("duration")}
            row.update({k: st.get(k) for k, _ in FIELDS})
            row.update({k: r.get(k) for k in RATE_FIELDS + COUNT_FIELDS})
            rows.append(row)
    return rows


def stamp(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


def with_change(rows: list[dict], key: str) -> list[str]:
    """Each row's value with the change since the last row that had one,
    e.g. "1800（+4）"; a day without the value shows "-" and is skipped."""
    out, before = [], None
    for row in rows:
        cur = row.get(key)
        d = delta(cur, before)
        out.append(("-" if cur is None else str(cur)) + (f"（{fmt_delta(d)}）" if d is not None else ""))
        if cur is not None:
            before = cur
    return out


def table(rows: list[dict], cols: list[tuple[str, str]], changed: set[str]) -> str:
    cells = {k: (with_change(rows, k) if k in changed else [("-" if r.get(k) is None else str(r[k])) for r in rows]) for k, _ in cols}
    lines = [" | ".join(label for _, label in cols)]
    for i in range(len(rows)):
        lines.append(" | ".join(cells[k][i] for k, _ in cols))
    return "\n".join(lines)


def show_account(snaps: list[dict]) -> str:
    rows = account_rows(snaps)
    cols = [("date", "日期"), ("follower", "粉丝"), ("total_click", "累计播放"), ("total_like", "累计点赞"),
            ("total_coin", "累计投币"), ("total_fav", "累计收藏"), ("incr_fans", "创作中心昨日涨粉"), ("incr_click", "昨日播放")]
    head = f"账号每日数据（{len(rows)} 天，{rows[0]['date']} 至 {rows[-1]['date']}），括号内为与上一份有该数据的快照之差："
    return head + "\n" + table(rows, cols, {"follower", "total_click", "total_like", "total_coin", "total_fav"})


def show_video(snaps: list[dict], bvid: str) -> str:
    rows = video_rows(snaps, bvid)
    if not rows:
        return f"快照里没有 {bvid}（它可能是在快照开始保存全部视频之前就超出了统计范围）。"
    cols = [("date", "日期")] + list(FIELDS) + [("tm_rate", "封标点击率%"), ("full_play_ratio", "完播率%"),
                                               ("interact_rate", "互动率%"), ("total_new_attention_cnt", "带来关注")]
    head = f"{bvid}「{rows[-1]['title']}」发布 {rows[-1]['published']}，{len(rows)} 天数据，括号内为与上一份有该数据的快照之差："
    return head + "\n" + table(rows, cols, {k for k, _ in FIELDS} | {"total_new_attention_cnt"})


def write_csv(path: Path, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["date"])
        w.writeheader()
        w.writerows(rows)


def export(snaps: list[dict], out: Path) -> str:
    out.mkdir(parents=True, exist_ok=True)
    acc, vids = account_rows(snaps), video_rows(snaps)
    write_csv(out / "account.csv", acc)
    write_csv(out / "videos.csv", vids)
    return f"已导出 {out / 'account.csv'}（{len(acc)} 行）和 {out / 'videos.csv'}（{len(vids)} 行）"


def main(argv: list[str] | None = None, folder: Path = STATS_DIR) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video", metavar="BV", help="one video's numbers, day by day")
    ap.add_argument("--csv", nargs="?", const=str(RAW / "history"), metavar="DIR", help="export account.csv and videos.csv")
    ap.add_argument("--days", type=int, metavar="N", help="only the last N snapshots in a printed series")
    args = ap.parse_args(argv)
    snaps = load(folder)
    if not snaps:
        print(f"bili_history: {folder} 里还没有快照，先运行 uv run tools/bili_stats.py", file=sys.stderr)
        return 1
    if args.csv:
        print(export(snaps, Path(args.csv).expanduser()))
        return 0
    if args.days:
        snaps = snaps[-args.days:]
    print(show_video(snaps, args.video) if args.video else show_account(snaps))
    return 0


if __name__ == "__main__":
    sys.exit(main())
