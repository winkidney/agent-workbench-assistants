"""Shared helpers for the bilibili scripts: config, the biliup cookie file,
HTTP with bilibili's usual headers, WBI signing, buvid cookies.

The endpoints are bilibili's unofficial web APIs (see
.agents/skills/bilibili-api/SKILL.md). Requests are paced (MIN_GAP seconds
apart) and a risk-control answer (-352, -412, HTTP 412, a v_voucher instead
of data) stops the run with a one-line error instead of retrying.
"""

from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import os
import shutil
import socket
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent.parent
RAW = HERE / "raw"
# Data that cannot be fetched again (daily stats snapshots): kept in git.
DATA = HERE / "data"
SECRETS = Path.home() / ".config" / "assistant" / "secrets"

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
MIN_GAP = 1.2

MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
    26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
    20, 34, 44, 52,
]


class BiliError(Exception):
    """A request failed; the message is one line, in Chinese, for the user."""


def ipv4_connection(address: tuple[str, int], timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, **_) -> socket.socket:
    """socket.create_connection over IPv4 only. Where IPv6 is advertised but
    does not route, a connect to bilibili's IPv6 address hung the scripts
    (a daily report never written), so every request goes over IPv4."""
    host, port = address
    err: OSError | None = None
    for family, kind, proto, _, addr in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
        sock = socket.socket(family, kind, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(addr)
            return sock
        except OSError as e:
            err = e
            sock.close()
    raise err or OSError(f"{host} 没有 IPv4 地址")


class _IPv4HTTPConnection(http.client.HTTPConnection):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._create_connection = ipv4_connection


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._create_connection = ipv4_connection


class _IPv4HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_IPv4HTTPConnection, req)


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


def ipv4_opener() -> Callable:
    """urlopen that connects over IPv4 only (proxies from the environment still apply)."""
    return urllib.request.build_opener(_IPv4HTTPHandler(), _IPv4HTTPSHandler()).open


def load_config(path: Path | None = None) -> dict:
    with open(path or HERE / "config.toml", "rb") as f:
        return tomllib.load(f)


def cookie_path(config: dict, folder: Path | None = None) -> Path:
    name = config.get("cookie_file", "bilibili-cookies.json")
    p = Path(name).expanduser()
    return p if p.is_absolute() else (folder or SECRETS) / name


INSTALL_HINT = "先安装（见 .agents/skills/bilibili-api/SKILL.md 的 Install）"


def find_biliup(config: dict, home: Path | None = None) -> str:
    """The biliup to run on this computer. config.toml is synced to all the
    user's computers, so a configured `biliup` that does not exist here is
    skipped (it may be another computer's), not an error. In order: the
    configured path or name, `biliup` on PATH, ~/.local/bin/biliup (where
    the bilibili-api skill installs it; biliup.exe on Windows). None of
    them: BiliError pointing to the install steps."""
    b = str(config.get("biliup") or "").strip()
    if b:
        found = shutil.which(str(Path(b).expanduser()))
        if found:
            return found
    found = shutil.which("biliup")
    if found:
        return found
    local = (home or Path.home()) / ".local" / "bin" / ("biliup.exe" if os.name == "nt" else "biliup")
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    where = f"config.toml 的 biliup（{b}）、PATH、{local}" if b else f"PATH、{local}"
    raise BiliError(f"没找到 biliup（找过 {where}）：{INSTALL_HINT}")


def login_hint(path: Path) -> str:
    return f"在终端运行 `biliup -u {path} login` 扫码登录，然后 `chmod 600 {path}`"


def read_cookies(path: Path) -> dict[str, str]:
    """The cookies in biliup's cookies.json, as name -> value. Refuses a
    file others can read. Never prints a value."""
    if not path.exists():
        raise BiliError(f"还没有登录 B 站：{login_hint(path)}")
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise BiliError(f"{path} 权限过宽，请运行 chmod 600 {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data["cookie_info"]["cookies"]
        cookies = {c["name"]: c["value"] for c in items if c.get("name")}
    except (ValueError, KeyError, TypeError):
        raise BiliError(f"{path} 不是 biliup 的登录文件；{login_hint(path)}") from None
    if not cookies.get("SESSDATA"):
        raise BiliError(f"登录文件里没有 SESSDATA；{login_hint(path)}")
    return cookies


def cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


class Client:
    """A paced HTTP client that keeps one cookie set for the whole run."""

    def __init__(self, cookies: dict[str, str] | None = None, opener: Callable | None = None, sleep: Callable = time.sleep, clock: Callable = time.monotonic):
        self.cookies = dict(cookies or {})
        self._open = opener or ipv4_opener()
        self._sleep = sleep
        self._clock = clock
        self._last = 0.0
        self._wbi: tuple[str, str] | None = None

    def post_form(self, url: str, form: dict, referer: str = "https://www.bilibili.com/", check: bool = True) -> dict:
        """POST a form (writes: only bili_comments.py send, after approval)."""
        return self.get_json(url, None, referer, check, data=urllib.parse.urlencode(form).encode())

    def post_json(self, url: str, params: dict, body: dict, referer: str = "https://member.bilibili.com/") -> dict:
        """POST a JSON body (the creator centre's edit; only after approval)."""
        return self.get_json(url, params, referer, True, data=json.dumps(body, ensure_ascii=False).encode(), content_type="application/json")

    def get_json(self, url: str, params: dict | None = None, referer: str = "https://www.bilibili.com/", check: bool = True, data: bytes | None = None, content_type: str = "application/x-www-form-urlencoded") -> dict:
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        wait = self._last + MIN_GAP - self._clock()
        if self._last and wait > 0:
            self._sleep(wait)
        headers = {"User-Agent": UA, "Referer": referer, "Accept": "application/json, text/plain, */*", "Accept-Encoding": "gzip"}
        if self.cookies:
            headers["Cookie"] = cookie_header(self.cookies)
        if data is not None:
            headers["Content-Type"] = content_type
            headers["Origin"] = referer.rstrip("/")
        req = urllib.request.Request(url, data=data, headers=headers)
        host = urllib.parse.urlsplit(url).netloc
        try:
            with self._open(req, timeout=20) as resp:
                body = resp.read()
                if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                    body = gzip.decompress(body)
        except urllib.error.HTTPError as e:
            if e.code == 412:
                raise BiliError(f"{host} 拒绝了请求（HTTP 412，风控），过几分钟再试") from None
            raise BiliError(f"{host} 返回 HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise BiliError(f"连不上 {host}：{getattr(e, 'reason', e)}") from None
        finally:
            self._last = self._clock()
        try:
            data = json.loads(body)
        except ValueError:
            raise BiliError(f"{host} 返回的不是 JSON（接口可能已变）") from None
        if check:
            check_code(data, host)
        return data

    # --- anonymous visitor cookies and WBI ---

    def ensure_buvid(self) -> None:
        if self.cookies.get("buvid3"):
            return
        d = self.get_json("https://api.bilibili.com/x/frontend/finger/spi").get("data") or {}
        if d.get("b_3"):
            self.cookies["buvid3"] = d["b_3"]
        if d.get("b_4"):
            self.cookies["buvid4"] = d["b_4"]

    def wbi_keys(self) -> tuple[str, str]:
        if self._wbi is None:
            d = self.get_json("https://api.bilibili.com/x/web-interface/nav", check=False).get("data") or {}
            img = (d.get("wbi_img") or {}).get("img_url", "")
            sub = (d.get("wbi_img") or {}).get("sub_url", "")
            if not img or not sub:
                raise BiliError("拿不到 WBI 签名密钥（nav 接口可能已变）")
            self._wbi = (key_from_url(img), key_from_url(sub))
        return self._wbi

    def get_wbi(self, url: str, params: dict, **kw) -> dict:
        img, sub = self.wbi_keys()
        return self.get_json(url, sign_wbi(params, img, sub), **kw)


def check_code(data: dict, host: str = "B 站") -> None:
    code = data.get("code", 0)
    if code == 0:
        if isinstance(data.get("data"), dict) and "v_voucher" in data["data"] and len(data["data"]) <= 2:
            raise BiliError(f"{host} 触发风控（v_voucher），过几分钟再试")
        return
    msg = data.get("message") or data.get("msg") or ""
    if code == -101:
        raise BiliError("B 站登录已失效：先试 `biliup -u <登录文件> renew`，不行就重新扫码登录")
    if code in (-352, -412):
        raise BiliError(f"{host} 触发风控（{code}），过几分钟再试")
    raise BiliError(f"{host} 返回错误 {code}：{msg}".rstrip("："))


def key_from_url(url: str) -> str:
    return url.rsplit("/", 1)[-1].split(".", 1)[0]


def mixin_key(img_key: str, sub_key: str) -> str:
    raw = img_key + sub_key
    return "".join(raw[i] for i in MIXIN_TAB if i < len(raw))[:32]


def sign_wbi(params: dict, img_key: str, sub_key: str, now: int | None = None) -> dict:
    """params plus wts and w_rid, as bilibili's web client signs them."""
    p = dict(params)
    p["wts"] = int(now if now is not None else time.time())
    clean = {k: "".join(ch for ch in str(v) if ch not in "!'()*") for k, v in sorted(p.items())}
    query = urllib.parse.urlencode(clean, quote_via=urllib.parse.quote)
    clean["w_rid"] = hashlib.md5((query + mixin_key(img_key, sub_key)).encode()).hexdigest()
    return clean


def strip_em(title: str) -> str:
    """Search results wrap the matched words in <em class="keyword">."""
    import html
    import re

    return html.unescape(re.sub(r"</?em[^>]*>", "", title or ""))


def fmt_num(n: int | float | None) -> str:
    if n is None:
        return "-"
    n = int(n)
    if abs(n) >= 10000:
        return f"{n / 10000:.1f}万"
    return str(n)


def fmt_delta(n: int | None) -> str:
    if n is None:
        return "-"
    return f"+{n}" if n > 0 else str(n)
