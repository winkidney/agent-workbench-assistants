#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright==1.65.2"]
# ///
"""Sign in to Quark Drive in a browser and save the login for kuake.

  uv run tools/login.py [--browser auto|firefox|chrome] [--timeout SECONDS]

Firefox (the default when installed): starts the system Firefox as a separate instance with a fresh temporary
profile (the user's own Firefox profiles are never read) at
https://pan.quark.cn. The user signs in there (scan the QR code with the Quark
app, or phone + SMS). As soon as the login cookies appear in that temporary
profile, Firefox is closed, the Cookie header for pan.quark.cn is handed to
`kuake auth save` through its environment (kuake keeps it in
~/.config/kuake/credentials.json, mode 600), and the temporary profile is
deleted.

Chrome (when Firefox is missing, or --browser chrome): opens Google Chrome
through Playwright with a fresh in-memory profile and reads the cookies from it.

Cookie values are never printed, logged or written anywhere else; only cookie
names are shown. Needs Firefox or Google Chrome, and a desktop.
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kuake  # noqa: E402

LOGIN_URL = "https://pan.quark.cn/"
HOST = "pan.quark.cn"
REQUIRED = ("__pus", "__puus")
# The login sets more cookies right after __pus; wait a moment for them.
SETTLE_SECONDS = 3
# Keep the temporary instance quiet: no first-run pages, no default-browser check.
USER_JS = """\
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);
user_pref("browser.aboutwelcome.enabled", false);
user_pref("signon.rememberSignons", false);
"""


def domain_matches(cookie_host: str, host: str = HOST) -> bool:
    """Whether a cookie for `cookie_host` is sent to `host` (Firefox's host column)."""
    h = cookie_host.lower()
    if h.startswith("."):
        return host == h[1:] or host.endswith(h)
    return host == h


def read_cookies(profile: Path, host: str = HOST) -> list[dict]:
    """Cookies of `profile` that a request to https://<host>/ carries, read from a copy."""
    db = profile / "cookies.sqlite"
    if not db.exists():
        return []
    with tempfile.TemporaryDirectory(prefix="quark-cookies-") as tmp:
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(db) + suffix)
            if src.exists():
                shutil.copyfile(src, Path(tmp) / ("cookies.sqlite" + suffix))
        con = sqlite3.connect(Path(tmp) / "cookies.sqlite")
        try:
            rows = con.execute("SELECT host, path, name, value, expiry FROM moz_cookies").fetchall()
        except sqlite3.Error:
            return []
        finally:
            con.close()
    now = time.time()
    out = []
    for h, path, name, value, expiry in rows:
        # expiry is seconds (older) or milliseconds (newer Firefox); 0 = session.
        exp = expiry / 1000 if expiry and expiry > 1e11 else expiry
        if domain_matches(h, host) and (path or "/") == "/" and not (exp and exp < now):
            out.append({"name": name, "value": value})
    return out


def cookie_header(cookies: list[dict]) -> str:
    """`name=value; …` for the given cookies (a later duplicate wins)."""
    seen = {}
    for c in cookies:
        if c.get("name") and c.get("value") is not None:
            seen[c["name"]] = c["value"]
    return "; ".join(f"{k}={v}" for k, v in seen.items())


def has_login(cookies: list[dict]) -> bool:
    names = {c.get("name") for c in cookies if c.get("value")}
    return all(r in names for r in REQUIRED)


def scrub(text: str, cookies: list[dict]) -> str:
    """Remove any cookie value that kuake might echo back."""
    for c in cookies:
        v = c.get("value") or ""
        if len(v) >= 4:
            text = text.replace(v, "***")
    return text


def firefox_login(firefox: str, timeout: int) -> list[dict]:
    profile = Path(tempfile.mkdtemp(prefix="quark-login-"))
    try:
        profile.chmod(0o700)
        (profile / "user.js").write_text(USER_JS)
        proc = subprocess.Popen(
            [firefox, "--no-remote", "--new-instance", "--profile", str(profile), LOGIN_URL],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        print("login.py: a Firefox window is open at pan.quark.cn; sign in there", file=sys.stderr, flush=True)
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if has_login(read_cookies(profile)):
                    time.sleep(SETTLE_SECONDS)
                    return read_cookies(profile)
                if proc.poll() is not None:
                    raise SystemExit("login.py: Firefox was closed before signing in")
                time.sleep(1)
            raise SystemExit(f"login.py: no login within {timeout} s; run it again")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def chrome_login(timeout: int) -> list[dict]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(
                channel="chrome",
                headless=False,
                # Without these the page sees an automated browser and may refuse the login.
                args=["--disable-blink-features=AutomationControlled"],
                ignore_default_args=["--enable-automation"],
            )
        except Exception as e:  # Chrome missing or no display
            raise SystemExit(f"login.py: cannot open Chrome: {str(e).splitlines()[0]}")
        try:
            context = browser.new_context(viewport=None)  # ephemeral: nothing kept on disk
            context.new_page().goto(LOGIN_URL, wait_until="domcontentloaded")
            print("login.py: a Chrome window is open at pan.quark.cn; sign in there", file=sys.stderr, flush=True)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not browser.is_connected() or not context.pages:
                    raise SystemExit("login.py: the window was closed before signing in")
                if has_login(context.cookies(LOGIN_URL)):
                    time.sleep(SETTLE_SECONDS)
                    return context.cookies(LOGIN_URL)
                time.sleep(1)
            raise SystemExit(f"login.py: no login within {timeout} s; run it again")
        finally:
            try:
                browser.close()
            except Exception:
                pass


def pick_browser(choice: str) -> tuple[str, str | None]:
    """("firefox", path) or ("chrome", None); auto prefers Firefox."""
    firefox = shutil.which("firefox")
    if choice == "firefox" and not firefox:
        raise SystemExit("login.py: firefox not found")
    if choice in ("auto", "firefox") and firefox:
        return "firefox", firefox
    return "chrome", None


def save(cookies: list[dict]) -> int:
    binary = kuake.install(kuake.load_config())
    env = kuake.child_env()
    for k in ("KUAKE_PUS", "KUAKE_PUUS"):
        env.pop(k, None)
    env["KUAKE_COOKIE"] = cookie_header(cookies)
    try:
        r = subprocess.run([str(binary), "auth", "save"], env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True)
    except OSError as e:
        print(kuake.start_failed(binary, e).replace("kuake.py:", "login.py:", 1), file=sys.stderr)
        return 1
    try:
        res = json.loads(r.stdout)
        ok, msg = bool(res.get("success")), scrub(str(res.get("message", "")), cookies)
    except ValueError:
        ok, msg = r.returncode == 0, scrub(r.stdout + r.stderr, cookies).strip()[:300]
    ok = ok and r.returncode == 0
    names = sorted({c["name"] for c in cookies})
    print(json.dumps({"success": ok, "message": msg, "cookie_names": names}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Sign in to Quark Drive in a browser and save the login for kuake.")
    ap.add_argument("--browser", choices=("auto", "firefox", "chrome"), default="auto",
                    help="auto (default): Firefox if installed, else Chrome")
    ap.add_argument("--timeout", type=int, default=300, help="seconds to wait for the sign-in (default 300)")
    a = ap.parse_args(argv)
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise SystemExit("login.py: no desktop display; run it from a terminal on this computer")
    kind, firefox = pick_browser(a.browser)
    cookies = firefox_login(firefox, a.timeout) if kind == "firefox" else chrome_login(a.timeout)
    return save(cookies)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
