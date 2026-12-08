#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Site-wide trends on bilibili, for topic brainstorming.

  uv run tools/bili_trends.py                  popular, rankings, hot searches, keyword searches
  uv run tools/bili_trends.py --keyword Godot  only a search for this keyword (repeatable)
  uv run tools/bili_trends.py --no-search      skip the keyword searches

Rankings are the overall one, or the partitions in config.toml
([trends.rankings], tid_v2 = name). Popular lists, rankings and hot searches
are fetched anonymously. The
keyword searches use the user's sign-in (the biliup cookie file in
config.toml; the user chose this on 2026-11-27, since anonymous search is
blocked by risk control), falling back to anonymous when there is none. They
list, for each keyword in config.toml ([trends].keywords), the most watched
videos published within [trends].search_days.
When risk control still blocks the search, the other lists are printed with
one line saying so. Saves raw/trends/<date>.json. Prints a one-line error and
exits 1 when nothing could be fetched (or a --keyword search fails).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bili_common import RAW, BiliError, Client, cookie_path, fmt_num, load_config, read_cookies, strip_em  # noqa: E402

API = "https://api.bilibili.com/x/web-interface/"
# The overall ranking; [trends.rankings] in config.toml replaces it with
# partition rankings (tid_v2 = name).
DEFAULT_RANKS = {0: "全站"}


def rankings_to_read(cfg: dict) -> dict[int, str]:
    """[trends.rankings] (tid_v2 = name) when set, else the overall ranking."""
    return {int(k): str(v) for k, v in (cfg.get("rankings") or {}).items()} or dict(DEFAULT_RANKS)


def video_row(v: dict) -> dict:
    s = v.get("stat") or {}
    return {
        "bvid": v.get("bvid", ""),
        "title": strip_em(v.get("title", "")),
        "up": (v.get("owner") or {}).get("name") or v.get("author", ""),
        "zone": v.get("tnamev2") or v.get("tname") or v.get("typename", ""),
        "pubdate": v.get("pubdate") or 0,
        "view": s.get("view", v.get("play")),
        "like": s.get("like", v.get("like")),
        "coin": s.get("coin"),
        "favorite": s.get("favorite", v.get("favorites")),
        "reply": s.get("reply", v.get("review")),
        "reason": (v.get("rcmd_reason") or {}).get("content", "") if isinstance(v.get("rcmd_reason"), dict) else "",
        "tags": v.get("tag", ""),
    }


def popular(client: Client, limit: int) -> list[dict]:
    d = client.get_json(API + "popular", {"pn": 1, "ps": min(limit, 50)}).get("data") or {}
    return [video_row(v) for v in (d.get("list") or [])[:limit]]


def ranking(client: Client, rid: int, limit: int) -> list[dict]:
    client.ensure_buvid()
    d = client.get_json(API + "ranking/v2", {"rid": rid, "type": "all", "web_location": "333.934"}).get("data") or {}
    return [video_row(v) for v in (d.get("list") or [])[:limit]]


def hot_searches(client: Client, limit: int) -> list[str]:
    d = client.get_json("https://s.search.bilibili.com/main/hotword", check=False)
    words = [w.get("show_name") or w.get("keyword", "") for w in d.get("list") or []]
    return [w for w in words if w][:limit]


def search(client: Client, keyword: str, days: int, limit: int, now: float) -> list[dict]:
    """The most watched videos for a keyword published within `days`."""
    client.ensure_buvid()
    begin = int(now - days * 86400)
    d = client.get_wbi(API + "wbi/search/type", {"search_type": "video", "keyword": keyword, "order": "click", "page": 1,
                                                  "pubtime_begin_s": begin, "pubtime_end_s": int(now)}).get("data") or {}
    rows = [video_row(v) for v in d.get("result") or [] if v.get("type", "video") == "video"]
    rows = [r for r in rows if r["pubdate"] >= begin]
    return sorted(rows, key=lambda r: r["view"] or 0, reverse=True)[:limit]


def search_client(config: dict, folder: Path | None = None) -> Client:
    """A client with the user's sign-in for searches; anonymous without one."""
    try:
        return Client(read_cookies(cookie_path(config, folder)))
    except BiliError:
        return Client()


def line(r: dict, now: float) -> str:
    age = (now - r["pubdate"]) / 86400 if r["pubdate"] else None
    bits = [f"- {r['bvid']}「{r['title']}」{r['up']}", f"[{r['zone']}]" if r["zone"] else "",
            f"播放 {fmt_num(r['view'])} 点赞 {fmt_num(r['like'])}", f"收藏 {fmt_num(r['favorite'])}" if r["favorite"] is not None else "",
            f"{age:.0f} 天前" if age is not None else "", f"（{r['reason']}）" if r["reason"] else ""]
    return " ".join(b for b in bits if b)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--keyword", action="append", help="search only this keyword (repeatable)")
    ap.add_argument("--no-search", action="store_true", help="skip the keyword searches")
    args = ap.parse_args(argv)
    try:
        config = load_config()
        cfg = config.get("trends", {})
        limit = int(cfg.get("limit", 20))
        days = int(cfg.get("search_days", 30))
        ranks = rankings_to_read(cfg)
        now = time.time()
        client = Client()
        out: dict = {"time": now}
        lines: list[str] = []
        if not args.keyword:
            out["popular"] = popular(client, limit)
            lines.append(f"## 综合热门（前 {len(out['popular'])}）")
            lines += [line(r, now) for r in out["popular"]]
            out["rankings"] = {}
            for rid, name in ranks.items():
                rows = ranking(client, rid, limit)
                out["rankings"][name] = rows
                title = f"{name}排行榜" if rid == 0 else f"{name}区排行榜"
                lines.append(f"## {title}（rid {rid}，前 {len(rows)}）")
                lines += [line(r, now) for r in rows]
            out["hot"] = hot_searches(client, limit)
            lines.append("## 热搜词")
            lines.append("、".join(out["hot"]))
        keywords = args.keyword or ([] if args.no_search else cfg.get("keywords", []))
        out["search"] = {}
        searcher = search_client(config) if keywords else client
        for kw in keywords:
            try:
                rows = search(searcher, kw, days, limit, now)
            except BiliError as e:
                # Search is the most guarded endpoint: keep what was fetched.
                if args.keyword:
                    raise
                lines.append(f"## 关键词搜索跳过：{e}")
                break
            out["search"][kw] = rows
            lines.append(f"## 搜索「{kw}」：近 {days} 天发布、按播放排序（前 {len(rows)}）")
            lines += [line(r, now) for r in rows] or ["（没有）"]
        folder = RAW / "trends"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{datetime.fromtimestamp(now).strftime('%Y-%m-%d-%H%M')}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        print("\n".join(lines))
    except BiliError as e:
        print(f"bili_trends: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
