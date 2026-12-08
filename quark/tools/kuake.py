#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""Run the pinned kuake CLI (Quark Drive) for this assistant.

  uv run tools/kuake.py install        download the pinned binary for this OS and
                                       architecture, check its SHA-256
  uv run tools/kuake.py <kuake args>   run kuake; its JSON result goes to stdout

Guards:
- the binary must match the pinned SHA-256 (a mismatch is reported, never ignored);
- kuake's .env loading is off, *DEBUG* variables are dropped, and stdin is
  /dev/null, so kuake never enters its stdin "pipe mode" (batch delete/download);
- cookies are never passed on the command line; logins go through
  tools/login.py, `auth clear` is for the user in a terminal;
- upload takes exactly `<file> <dest>` plus known options; the file must be a
  regular file outside hidden, credential and system locations, and kuake gets
  its resolved path; `--policy skip` is added unless a policy is given;
- download writes only to a directory outside those locations (default
  raw/downloads/) and never over an existing file.
Hard links to a sensitive file cannot be recognised by path.
"""
import hashlib
import os
import platform
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
HOME = Path.home()
DEFAULT_DOWNLOADS = HERE / "raw" / "downloads"

SENSITIVE_NAMES = {
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials.json", "credentials",
    "known_hosts", "authorized_keys", "cookies.sqlite", "key4.db", "logins.json",
}
SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".kdbx", ".gpg", ".asc"}
UPLOAD_OPTIONS = {"--max_upload_parallel", "--max-upload-parallel", "--upload-parallel", "--policy"}
POLICIES = {"skip", "overwrite", "rsync"}
DOWNLOAD_OPTIONS = {"--workers"}


def sensitive_roots() -> list[Path]:
    roots = [Path(p) for p in ("/etc", "/proc", "/sys", "/dev", "/root", "/boot", "/var", "/run")]
    roots += [HOME / ".config", HOME / ".local", HOME / ".var"]
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "KUAKE_CONFIG_DIR"):
        if os.environ.get(var):
            roots.append(Path(os.environ[var]).expanduser().resolve())
    return roots


def load_config(path: Path = HERE / "config.toml") -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)["kuake"]


OS_NAMES = {"linux": "linux", "darwin": "darwin", "windows": "windows"}
ARCH_NAMES = {"x86_64": "amd64", "amd64": "amd64", "x64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def platform_key(system: str | None = None, machine: str | None = None) -> str:
    """This computer as upstream names its builds: linux-amd64, darwin-arm64, …"""
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    os_name = OS_NAMES.get(system)
    arch = ARCH_NAMES.get(machine)
    if not os_name or not arch:
        raise SystemExit(f"kuake.py: kuake has no build for this computer ({system or '?'} on {machine or '?'}); "
                         "upstream publishes Linux, macOS and Windows builds for amd64 and arm64 only")
    return f"{os_name}-{arch}"


def load_example(path: Path = HERE / "config.example.toml") -> dict:
    """[kuake] of the catalog's config.example.toml: always the current builds."""
    try:
        with open(path, "rb") as f:
            return tomllib.load(f).get("kuake", {})
    except FileNotFoundError:
        return {}


def select_build(cfg: dict, key: str | None = None, example: dict | None = None) -> dict:
    """cfg with `url`, `sha256` and `binary` for this computer's build.

    config.toml is synced to every computer the user has, so nothing in it
    names one computer. Builds come from [kuake.builds."<os>-<arch>"] of
    config.toml, else of config.example.toml (an install from before
    per-platform builds has none). [kuake.fallback] maps a platform without
    a build of its own to one that runs there ("darwin-arm64" =
    "darwin-amd64": Rosetta); it applies only on the platform it names.
    The old top-level url and sha256 are a linux-amd64 build, so they are
    used as they are on linux-amd64 only."""
    key = key or platform_key()
    builds = cfg.get("builds")
    if not builds:
        if key == "linux-amd64" and cfg.get("url") and cfg.get("sha256"):
            return cfg
        ex = load_example() if example is None else example
        # The example's version and binary name go with its builds.
        cfg = {**ex, **({"fallback": cfg["fallback"]} if "fallback" in cfg else {})}
        builds = cfg.get("builds") or {}
    fallback = cfg.get("fallback")
    if fallback is None:
        fallback = (load_example() if example is None else example).get("fallback") or {}
    target = key if key in builds else fallback.get(key)
    build = builds.get(target) if target else None
    if not build:
        have = ", ".join(sorted(builds)) or "none"
        hint = (' (an Apple silicon Mac can run the darwin-amd64 build under Rosetta: add "darwin-arm64" = "darwin-amd64" '
                "under [kuake.fallback] in config.toml)") if key == "darwin-arm64" and "darwin-amd64" in builds else ""
        raise SystemExit(f"kuake.py: kuake {cfg.get('version', '')} publishes no {key} build; builds: {have}{hint}")
    binary = cfg["binary"]
    if target.startswith("windows-") and not binary.lower().endswith(".exe"):
        binary += ".exe"
    return {**cfg, "url": build["url"], "sha256": build["sha256"], "binary": binary}


def start_failed(binary: Path, err: OSError) -> str:
    """A one-line reason a kuake binary did not start, with what to do."""
    msg = f"kuake.py: could not start {binary.name}: {err.strerror or err}"
    if platform.system() == "Darwin" and platform.machine().lower() == "arm64":
        msg += ("; on Apple silicon the darwin-amd64 build needs Rosetta 2: "
                "run `softwareupdate --install-rosetta` in a terminal, then try again")
    return msg


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def install(cfg: dict, base: Path = HERE) -> Path:
    cfg = select_build(cfg)
    want = cfg["sha256"].strip().lower()
    binary = base / cfg["binary"]
    if binary.exists():
        got = sha256_of(binary)
        if got == want:
            return binary
        print(f"kuake.py: warning: {binary.name} has SHA-256 {got}, expected {want}; downloading it again", file=sys.stderr)
    binary.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=binary.parent, prefix=".kuake-", suffix=".download")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f, urllib.request.urlopen(cfg["url"], timeout=120) as r:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        got = sha256_of(tmp)
        if got != want:
            raise SystemExit(f"kuake.py: downloaded binary has SHA-256 {got}, expected {want}; not installed")
        tmp.chmod(0o755)
        tmp.replace(binary)
    finally:
        tmp.unlink(missing_ok=True)
    return binary


def sensitive_reason(local: str) -> str | None:
    """Why a local path must not be read or written, or None."""
    p = Path(local).expanduser().resolve()
    for root in sensitive_roots():
        if p == root or root in p.parents:
            return f"{root} is a system or credential location"
    for part in p.parts:
        if part.startswith("."):
            return f"{part} is a hidden file or folder"
    if p.name.lower() in SENSITIVE_NAMES or p.suffix.lower() in SENSITIVE_SUFFIXES:
        return f"{p.name} looks like a credential file"
    return None


def _options(rest: list[str], allowed: set[str]) -> tuple[list[str], str | None]:
    """Validate `--opt value` pairs; return them and an error."""
    out = []
    i = 0
    while i < len(rest):
        opt = rest[i]
        if opt not in allowed or i + 1 >= len(rest):
            return out, f"unexpected argument {opt!r}"
        out += [opt, rest[i + 1]]
        i += 2
    return out, None


def prepare(args: list[str]) -> tuple[list[str] | None, str | None]:
    """Return (arguments to pass to kuake, None) or (None, why refused)."""
    if any(a in ("-cookies", "--cookies") or a.startswith(("-cookies=", "--cookies=")) for a in args):
        return None, "cookies are never passed on the command line; the user saves them with `kuake auth save`"
    cmd = args[0]
    if cmd == "auth" and args[1:] != ["status"]:
        return None, "only `auth status` runs here; sign in with `uv run tools/login.py`; `auth clear` is run by the user in a terminal"
    if cmd == "upload":
        if len(args) < 3 or args[1].startswith("-") or args[2].startswith("-"):
            return None, "usage: upload <file> <dest> [--policy skip|overwrite|rsync] [--max_upload_parallel N]"
        local = Path(args[1]).expanduser().resolve()
        reason = sensitive_reason(args[1])
        if reason:
            return None, f"refusing to upload {args[1]}: {reason}"
        if not local.is_file():
            return None, f"{args[1]} is not a regular file (upload one file per call)"
        opts, err = _options(args[3:], UPLOAD_OPTIONS)
        if err:
            return None, err
        policy = [opts[i + 1] for i in range(0, len(opts), 2) if opts[i] == "--policy"]
        if any(p.lower() not in POLICIES for p in policy):
            return None, "--policy must be skip, overwrite or rsync"
        if not policy:
            opts += ["--policy", "skip"]
        return ["upload", str(local), args[2], *opts], None
    if cmd == "download":
        if len(args) < 2 or args[1].startswith("-"):
            return None, "usage: download <remote path> [local dir] [--workers N]"
        rest = args[2:]
        dest = DEFAULT_DOWNLOADS
        if rest and not rest[0].startswith("-"):
            dest = Path(rest[0]).expanduser().resolve()
            rest = rest[1:]
        reason = sensitive_reason(str(dest))
        if reason:
            return None, f"refusing to download into {dest}: {reason}"
        if dest.exists() and not dest.is_dir():
            return None, f"{dest} exists and is not a folder; download into a folder"
        opts, err = _options(rest, DOWNLOAD_OPTIONS)
        if err:
            return None, err
        dest.mkdir(parents=True, exist_ok=True)
        return ["download", args[1], str(dest) + os.sep, *opts], None
    return list(args), None


def child_env() -> dict:
    env = {k: v for k, v in os.environ.items() if "DEBUG" not in k.upper()}
    env["KUAKE_LOAD_DOTENV"] = "0"
    return env


def main(argv: list[str]) -> int:
    if argv[:1] == ["install"]:
        binary = install(load_config())
        print(f"kuake ready at {binary.relative_to(HERE)}")
        return 0
    if not argv:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    args, refused = prepare(argv)
    if refused:
        print(f"kuake.py: {refused}", file=sys.stderr)
        return 2
    binary = install(load_config())
    try:
        return subprocess.run([str(binary), *args], env=child_env(), stdin=subprocess.DEVNULL).returncode
    except OSError as e:
        print(start_failed(binary, e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
