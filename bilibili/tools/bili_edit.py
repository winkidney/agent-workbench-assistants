#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright"]
# ///
"""Description edits on the user's published videos, after approval.

  uv run tools/bili_edit.py status BV…          review state and current description
  uv run tools/bili_edit.py apply FILE.json     do the "desc" items with status "approved"

FILE.json (drafts/<date>-<slug>.json, shared with bili_promo.py) items:

  {"kind": "desc", "bvid": "BV…", "text": "<the whole new description>", "status": "approved"}

The edit endpoint (member.bilibili.com/x/vu/web/edit) takes every setting of
the video, and a wrong one would change it (the AI declaration, tags,
topic…). So the request is not built here: a headless Chrome signed in with
the cookie file opens the creator centre's edit page, presses 立即投稿 and
the request the site builds is caught and aborted before it leaves
(raw/edit/<BV>-template.json). Only its `desc` is replaced, and it is sent.
Before and after, the full settings (x/vupre/web/archive/view) are saved to
raw/edit/<BV>-before.json / -after.json and compared: anything besides the
description and the review state is reported. The video goes through review
again (state -6 "修改内容待审核…"); visitors see the old description until
it passes. Needs Chrome (/usr/bin/google-chrome) or Playwright's Chromium.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bili_common import RAW, UA, BiliError, Client, cookie_path, load_config, read_cookies  # noqa: E402
from bili_comments import is_risk, load_json, save_json  # noqa: E402

VIEW = "https://member.bilibili.com/x/vupre/web/archive/view"
EDIT_PAGE = "https://member.bilibili.com/platform/upload/video/frame?type=edit&version=new&aid=0&bvid={bvid}"
EDIT_DIR = RAW / "edit"
DESC_MAX = 2000
GAP = 5.0
# What an edit of the description alone may change in the settings.
EXPECTED = ("archive.desc", "archive.desc_v2", "archive.state", "archive.primary_state", "archive.state_desc",
            "archive.state_panel", "archive.chapter.", "archive.mtime")


def settings(client: Client, bvid: str) -> dict:
    d = client.get_json(VIEW, {"bvid": bvid}, referer="https://member.bilibili.com/").get("data") or {}
    if not d.get("archive"):
        raise BiliError(f"创作中心读不到 {bvid}（不是你的稿件？）")
    return d


def capture(bvid: str, cookies: dict[str, str]) -> dict:
    """The edit request the creator centre builds for this video, unchanged,
    caught before it is sent. {"url", "body"}."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise BiliError("缺少 playwright：用 `uv run tools/bili_edit.py` 运行（会自动安装）") from None
    got: dict = {}

    def block(route):
        got.update(url=route.request.url.split("?")[0], body=route.request.post_data)
        route.abort()

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True, channel="chrome")
        except Exception:
            browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={"width": 1500, "height": 1100}, locale="zh-CN", user_agent=UA)
            ctx.add_cookies([{"name": k, "value": v, "domain": ".bilibili.com", "path": "/"} for k, v in cookies.items()])
            page = ctx.new_page()
            page.route("**/x/vu/web/edit**", block)
            page.route("**/x/vu/web/add**", lambda r: r.abort())
            page.goto(EDIT_PAGE.format(bvid=bvid), wait_until="domcontentloaded", timeout=60000)
            page.get_by_text("立即投稿", exact=True).wait_for(timeout=30000)
            page.wait_for_timeout(3000)
            page.get_by_text("立即投稿", exact=True).click()
            for _ in range(30):
                if got:
                    break
                page.wait_for_timeout(500)
        finally:
            browser.close()
    if not got.get("body"):
        raise BiliError(f"没截到 {bvid} 的编辑请求（编辑页可能变了，或弹了确认框）")
    return {"url": got["url"], "body": json.loads(got["body"])}


def flat(d, pre: str = "") -> dict:
    out = {}
    for k, v in (d.items() if isinstance(d, dict) else enumerate(d)):
        key = f"{pre}{k}"
        if isinstance(v, (dict, list)) and v:
            out.update(flat(v, key + "."))
        else:
            out[key] = v
    return out


def unexpected(before: dict, after: dict) -> list[str]:
    """Settings that changed besides the description and the review state."""
    fb, fa = flat(before), flat(after)
    keys = sorted(k for k in set(fb) | set(fa) if fb.get(k) != fa.get(k))
    return [f"{k}: {json.dumps(fb.get(k), ensure_ascii=False)[:60]} → {json.dumps(fa.get(k), ensure_ascii=False)[:60]}"
            for k in keys if not k.startswith(EXPECTED)]


def check_item(item: dict) -> str | None:
    if not str(item.get("bvid", "")).startswith("BV"):
        return "bvid 不对"
    t = (item.get("text") or "").strip()
    if not t:
        return "简介为空"
    if len(t) > DESC_MAX:
        return f"简介超过 {DESC_MAX} 字"
    return None


def edit_desc(client: Client, item: dict, grab=capture, folder: Path = EDIT_DIR) -> dict:
    bvid, text = item["bvid"], item["text"].strip()
    folder.mkdir(parents=True, exist_ok=True)
    before = settings(client, bvid)
    save_json(folder / f"{bvid}-before.json", before)
    if before["archive"].get("desc", "") == text:
        return {"note": "简介本来就是这样，没有提交"}
    template = grab(bvid, client.cookies)
    save_json(folder / f"{bvid}-template.json", template)
    body = dict(template["body"])
    if body.get("desc") != before["archive"].get("desc") or body.get("aid") != before["archive"].get("aid"):
        raise BiliError("编辑页给的参数和当前稿件对不上，没有提交")
    body["desc"] = text
    client.post_json(template["url"], {"t": int(time.time() * 1000), "csrf": client.cookies.get("bili_jct", "")}, body)
    after = settings(client, bvid)
    save_json(folder / f"{bvid}-after.json", after)
    return {"state": after["archive"].get("state_desc"), "desc_saved": after["archive"].get("desc") == text,
            "unexpected": unexpected(before, after)}


def cmd_apply(client: Client, path: Path, grab=capture, sleep=time.sleep, now=time.time, folder: Path = EDIT_DIR) -> str:
    data = load_json(path, None)
    if not data:
        raise BiliError(f"读不到 {path}")
    if not client.cookies.get("bili_jct"):
        raise BiliError("登录文件里没有 bili_jct，不能操作；请重新扫码登录")
    lines, acted = [], False
    for item in [i for i in data.get("items", []) if i.get("kind") == "desc" and i.get("status") == "approved"]:
        err = check_item(item)
        if err:
            item.update(status="failed", error=err)
            lines.append(f"{item.get('bvid')}：失败，{err}")
            continue
        if acted:
            sleep(GAP)
        acted = True
        try:
            result = edit_desc(client, item, grab, folder)
        except BiliError as e:
            msg = str(e)
            if is_risk(msg) or "412" in msg:
                lines.append(f"遇到风控停下：{msg}（剩下的保持已批准）")
                break
            item.update(status="failed", error=msg)
            lines.append(f"{item['bvid']}：失败，{msg}")
            save_json(path, data)
            continue
        item.update(status="done", result=result, done_at=datetime.fromtimestamp(now()).strftime("%Y-%m-%d %H:%M"), error="")
        line = f"{item['bvid']}：" + (result.get("note") or f"已提交，{result['state']}")
        if result.get("desc_saved") is False:
            line += "；但读回的简介和提交的不一样，去创作中心看一眼"
        if result.get("unexpected"):
            line += "；**还有别的设置变了**：" + "；".join(result["unexpected"])
        lines.append(line)
        save_json(path, data)
    save_json(path, data)
    return "\n".join(lines) or "没有已批准的简介修改"


def cmd_status(client: Client, bvid: str) -> str:
    a = settings(client, bvid)["archive"]
    return f"{bvid}「{a.get('title', '')}」状态：{a.get('state_desc', '')}\n简介：\n{a.get('desc', '')}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["status", "apply"])
    ap.add_argument("target", help="BV… (status) or FILE.json (apply)")
    args = ap.parse_args(argv)
    try:
        client = Client(read_cookies(cookie_path(load_config())))
        print(cmd_status(client, args.target) if args.action == "status" else cmd_apply(client, Path(args.target)))
    except BiliError as e:
        print(f"bili_edit: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
