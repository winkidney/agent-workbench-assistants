#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Pinned comments on the user's published videos.

  uv run tools/bili_promo.py show FILE.json   what each item would change (reads only)
  uv run tools/bili_promo.py apply FILE.json  carry out the items with status "approved"
  uv run tools/bili_promo.py verify FILE.json look at the done pins as a signed-out visitor again

FILE.json (drafts/<date>-<slug>.json) lists items:

  {"items": [
    {"kind": "pin", "bvid": "BV…", "text": "…", "status": "approved"}
  ]}

pin posts `text` as a new top-level comment by the user and pins it; the
comment pinned before, if any, is unpinned first (and pinned again if the new
pin fails). Description items ("desc") in the same file are done by
tools/bili_edit.py. Only items with status
"approved" are done, which only the user's approval sets; each ends "done"
(with what was posted) or "failed" (with error). The first risk-control
answer stops the run and leaves the rest approved.

A pin whose text has a link to another site is looked at as a signed-out
visitor right after it is pinned, and again by `verify`: visibility is 正常,
折叠 (folded), 隐藏 (hidden), or 看不到 (not the visitor's pinned comment).
The BV numbers that became links are listed (content.jump_url).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bili_common import BiliError, Client, cookie_path, load_config, read_cookies  # noqa: E402
from bili_comments import REPLY_ADD, check_reply, fold_state, has_link, is_risk, load_json, save_json, visitor  # noqa: E402

# Defined here: bili_comments no longer exports it.
BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")

VIEW = "https://api.bilibili.com/x/web-interface/view"
REPLIES = "https://api.bilibili.com/x/v2/reply"
REPLY_TOP = "https://api.bilibili.com/x/v2/reply/top"
GAP = 5.0


def video(client: Client, bvid: str) -> dict:
    d = client.get_json(VIEW, {"bvid": bvid}).get("data") or {}
    if not d.get("aid"):
        raise BiliError(f"找不到稿件 {bvid}")
    return d


def pinned(client: Client, aid: int) -> dict | None:
    """The comment the uploader pinned on the video, or None."""
    d = client.get_json(REPLIES, {"type": 1, "oid": aid, "sort": 2, "pn": 1, "ps": 1}).get("data") or {}
    top = (d.get("upper") or {}).get("top")
    return top if isinstance(top, dict) and top.get("rpid") else None


def check_item(item: dict) -> str | None:
    if item.get("kind") != "pin":
        return "kind 只能是 pin（简介用 bili_edit.py）"
    if not str(item.get("bvid", "")).startswith("BV"):
        return "bvid 不对"
    return check_reply(item.get("text", ""))


def do_pin(client: Client, item: dict, csrf: str) -> dict:
    v = video(client, item["bvid"])
    aid, uri = v["aid"], f"https://www.bilibili.com/video/{item['bvid']}"
    old = pinned(client, aid)
    d = client.post_form(REPLY_ADD, {"oid": aid, "type": 1, "message": item["text"].strip(), "plat": 1, "csrf": csrf}, referer=uri)
    rpid = (d.get("data") or {}).get("rpid")
    if not rpid:
        raise BiliError("评论发出去了，但没拿到 rpid，没法置顶；去 App 里手动置顶")
    if old:
        client.post_form(REPLY_TOP, {"oid": aid, "type": 1, "rpid": old["rpid"], "action": 0, "csrf": csrf}, referer=uri)
    try:
        client.post_form(REPLY_TOP, {"oid": aid, "type": 1, "rpid": rpid, "action": 1, "csrf": csrf}, referer=uri)
    except BiliError as e:
        if old:
            try:
                client.post_form(REPLY_TOP, {"oid": aid, "type": 1, "rpid": old["rpid"], "action": 1, "csrf": csrf}, referer=uri)
            except BiliError:
                pass
        raise BiliError(f"评论已发出（rpid {rpid}），但置顶失败：{e}") from None
    return {"rpid": rpid, "unpinned": old["rpid"] if old else None}


def pin_visibility(guest: Client, bvid: str, rpid: int, text: str) -> dict:
    """How a signed-out visitor sees the pin: its state, and which of the
    BV numbers in it the site turned into links."""
    top = pinned(guest, video(guest, bvid)["aid"])
    if not top or top.get("rpid") != rpid:
        return {"visibility": "看不到", "bv_links": [], "bv_plain": BV_RE.findall(text)}
    # jump_url is keyed by what was written: a bare BV number, or the full
    # https://www.bilibili.com/video/BV… link the copywriting rules ask for.
    jump = " ".join(((top.get("content") or {}).get("jump_url") or {}))
    bvs = BV_RE.findall(text)
    return {"visibility": fold_state(top), "bv_links": [b for b in bvs if b in jump], "bv_plain": [b for b in bvs if b not in jump]}


def visibility_line(item: dict) -> str:
    v = item.get("visibility") or {}
    line = f"{item['bvid']}：未登录查看 {v.get('visibility', '-')}"
    if v.get("bv_plain"):
        line += f"；这些 BV 号没变成链接：{'、'.join(v['bv_plain'])}"
    return line


def cmd_verify(path: Path, guest: Client | None = None, now=time.time) -> str:
    data = load_json(path, None)
    if not data:
        raise BiliError(f"读不到 {path}")
    todo = [i for i in data.get("items", []) if i.get("status") == "done" and (i.get("result") or {}).get("rpid")]
    if not todo:
        return "没有已置顶的条目"
    guest = guest or visitor()
    for i in todo:
        i["visibility"] = pin_visibility(guest, i["bvid"], i["result"]["rpid"], i["text"])
        i["visibility_at"] = datetime.fromtimestamp(now()).strftime("%Y-%m-%d %H:%M")
    save_json(path, data)
    return "\n".join(visibility_line(i) for i in todo)


def cmd_show(client: Client, path: Path) -> str:
    data = load_json(path, None)
    if not data:
        raise BiliError(f"读不到 {path}")
    lines = []
    for n, item in enumerate(data.get("items", []), 1):
        err = check_item(item)
        v = video(client, item["bvid"]) if not err else {}
        head = f"{n}. [{item.get('status', '?')}] {item.get('kind')} {item.get('bvid')}「{v.get('title', '')}」"
        lines.append(head + (f"  错误：{err}" if err else ""))
        if err:
            continue
        old = pinned(client, v["aid"])
        lines.append("   现在的置顶：" + ((((old or {}).get("content") or {}).get("message") or "").replace("\n", " ⏎ ") or "（无）"))
        lines.append("   新置顶：" + item["text"].strip().replace("\n", " ⏎ "))
    return "\n".join(lines)


def cmd_apply(client: Client, path: Path, sleep=time.sleep, now=time.time, guest: Client | None = None) -> str:
    data = load_json(path, None)
    if not data:
        raise BiliError(f"读不到 {path}")
    csrf = client.cookies.get("bili_jct")
    if not csrf:
        raise BiliError("登录文件里没有 bili_jct，不能操作；请重新扫码登录")
    done, failed, stopped, acted = 0, 0, "", False
    for item in [i for i in data.get("items", []) if i.get("status") == "approved"]:
        err = check_item(item)
        if err:
            item.update(status="failed", error=err)
            failed += 1
            continue
        if acted:
            sleep(GAP)
        acted = True
        try:
            result = do_pin(client, item, csrf)
        except BiliError as e:
            msg = str(e)
            if is_risk(msg) or "412" in msg:
                stopped = msg
                break
            item.update(status="failed", error=msg)
            failed += 1
            save_json(path, data)
            continue
        item.update(status="done", result=result, done_at=datetime.fromtimestamp(now()).strftime("%Y-%m-%d %H:%M"), error="")
        done += 1
        save_json(path, data)
    save_json(path, data)
    linked = [i for i in data.get("items", []) if i.get("status") == "done" and has_link(i.get("text", "")) and not i.get("visibility")]
    checks = []
    if linked and not stopped:
        guest = guest or visitor()
        for i in linked:
            try:
                i["visibility"] = pin_visibility(guest, i["bvid"], i["result"]["rpid"], i["text"])
            except BiliError as e:
                i["visibility"] = {"visibility": f"未查到（{e}）"}
            i["visibility_at"] = datetime.fromtimestamp(now()).strftime("%Y-%m-%d %H:%M")
            checks.append(visibility_line(i))
        save_json(path, data)
    out = f"完成 {done} 项，失败 {failed} 项"
    if stopped:
        out += f"；遇到风控停下：{stopped}（剩下的保持已批准）"
    if checks:
        out += "\n带外链的置顶，未登录查看：\n" + "\n".join(checks)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["show", "apply", "verify"])
    ap.add_argument("file", type=Path)
    args = ap.parse_args(argv)
    try:
        if args.action == "verify":
            print(cmd_verify(args.file))
            return 0
        client = Client(read_cookies(cookie_path(load_config())))
        print(cmd_show(client, args.file) if args.action == "show" else cmd_apply(client, args.file))
    except BiliError as e:
        print(f"bili_promo: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
