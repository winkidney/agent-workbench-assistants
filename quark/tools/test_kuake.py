#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""Tests for kuake.py (no network, no kuake binary): uv run tools/test_kuake.py"""
import hashlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kuake  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        # A plain work folder outside home's hidden folders (TMPDIR may be anywhere).
        self.dir = Path(tempfile.mkdtemp(dir="/tmp", prefix="kuaketest-"))
        self.file = self.dir / "clip.mp4"
        self.file.write_bytes(b"x")

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.dir)], check=True)

    def refused(self, args):
        out, why = kuake.prepare(args)
        self.assertIsNone(out, args)
        return why

    def allowed(self, args):
        out, why = kuake.prepare(args)
        self.assertIsNone(why, args)
        return out


class Cookies(Base):
    def test_cookie_flags_refused(self):
        for a in (["-cookies", "x", "list"], ["--cookies=x", "list"], ["-cookies=x", "user"], ["list", "--cookies", "x"]):
            self.assertIn("cookies", self.refused(a))

    def test_only_auth_status(self):
        self.allowed(["auth", "status"])
        for a in (["auth"], ["auth", "save"], ["auth", "clear"], ["auth", "status", "x"]):
            self.refused(a)


class Upload(Base):
    def test_plain_upload_gets_resolved_path_and_skip_policy(self):
        os.chdir(self.dir)
        out = self.allowed(["upload", "clip.mp4", "/v/clip.mp4"])
        self.assertEqual(out, ["upload", str(self.file), "/v/clip.mp4", "--policy", "skip"])

    def test_explicit_policy_kept(self):
        out = self.allowed(["upload", str(self.file), "/v/a.mp4", "--policy", "overwrite"])
        self.assertEqual(out[-2:], ["--policy", "overwrite"])
        self.refused(["upload", str(self.file), "/v/a.mp4", "--policy", "delete"])

    def test_flags_before_paths_and_unknown_options_refused(self):
        self.refused(["upload", "--policy", "overwrite", str(self.file), "/x"])
        self.refused(["upload", str(self.file), "/x", "--evil", "1"])
        self.refused(["upload", str(self.file), "/x", "--policy"])
        self.refused(["upload", str(self.file)])

    def test_directories_refused(self):
        self.assertIn("regular file", self.refused(["upload", str(self.dir), "/x"]))
        self.refused(["upload", "~", "/x"])

    def test_sensitive_files_refused(self):
        home = Path.home()
        env = self.dir / ".env.local"
        env.write_text("A=1")
        key = self.dir / "server.key"
        key.write_text("k")
        for p in [home / ".ssh" / "id_ed25519", home / ".zsh_history", home / ".config" / "kuake" / "credentials.json",
                  home / ".mozilla" / "x" / "cookies.sqlite", Path("/etc/passwd"), env, key, "~/.ssh/id_rsa"]:
            self.refused(["upload", str(p), "/x"])

    def test_symlink_to_sensitive_refused(self):
        link = self.dir / "innocent.mp4"
        link.symlink_to(Path.home() / ".ssh" / "id_ed25519")
        self.refused(["upload", str(link), "/x"])

    def test_kuake_config_dir_is_sensitive(self):
        conf = self.dir / "kconf"
        conf.mkdir()
        f = conf / "data.bin"
        f.write_bytes(b"x")
        with mock.patch.dict(os.environ, {"KUAKE_CONFIG_DIR": str(conf)}):
            self.refused(["upload", str(f), "/x"])


class Download(Base):
    def test_default_destination(self):
        with mock.patch.object(kuake, "DEFAULT_DOWNLOADS", self.dir / "dl"):
            out = self.allowed(["download", "/a.zip"])
        self.assertEqual(out, ["download", "/a.zip", str(self.dir / "dl") + os.sep])
        self.assertTrue((self.dir / "dl").is_dir())

    def test_named_folder_and_workers(self):
        out = self.allowed(["download", "/folder", str(self.dir / "v1.2"), "--workers", "4"])
        self.assertEqual(out[2], str(self.dir / "v1.2") + os.sep)
        self.assertEqual(out[3:], ["--workers", "4"])
        with mock.patch.object(kuake, "DEFAULT_DOWNLOADS", self.dir / "dl"):
            self.assertEqual(self.allowed(["download", "/f", "--workers", "2"])[3:], ["--workers", "2"])

    def test_sensitive_or_file_destinations_refused(self):
        for d in ["~/.ssh/", "~/.bashrc", "/etc", str(Path.home() / ".config" / "autostart")]:
            self.refused(["download", "/payload", d])
        self.assertIn("not a folder", self.refused(["download", "/a", str(self.file)]))
        self.refused(["download", "/a", str(self.dir), "--bogus", "1"])


class Main(Base):
    def test_refused_command_runs_nothing(self):
        with mock.patch.object(kuake, "install") as inst, mock.patch.object(kuake.subprocess, "run") as run:
            self.assertEqual(kuake.main(["auth", "save"]), 2)
        inst.assert_not_called()
        run.assert_not_called()

    def test_child_gets_safe_env_and_no_stdin(self):
        with mock.patch.dict(os.environ, {"KUake_DEBUG": "1", "KUAKE_LOAD_DOTENV": "1"}), \
             mock.patch.object(kuake, "load_config", return_value={}), \
             mock.patch.object(kuake, "install", return_value=Path("/bin/kuake")), \
             mock.patch.object(kuake.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(kuake.main(["list", "/"]), 0)
        (cmd,), kw = run.call_args
        self.assertEqual(cmd, ["/bin/kuake", "list", "/"])
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        self.assertEqual(kw["env"]["KUAKE_LOAD_DOTENV"], "0")
        self.assertNotIn("KUake_DEBUG", kw["env"])


class Install(Base):
    def setUp(self):
        super().setUp()
        # These configs are the old single linux-amd64 build: test as that computer.
        patcher = mock.patch.object(kuake, "platform_key", return_value="linux-amd64")
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_download(self, data):
        fake = mock.MagicMock()
        fake.__enter__.return_value.read.side_effect = [data, b""]
        return mock.patch.object(kuake.urllib.request, "urlopen", return_value=fake)

    def test_hash_mismatch_is_not_installed(self):
        cfg = {"binary": "bin/k", "url": "https://example.invalid/k", "sha256": "0" * 64}
        with self.fake_download(b"evil"), self.assertRaises(SystemExit):
            kuake.install(cfg, self.dir)
        self.assertEqual(list((self.dir / "bin").iterdir()), [])

    def test_matching_binary_installed_executable(self):
        data = b"binary"
        cfg = {"binary": "bin/k", "url": "https://example.invalid/k", "sha256": hashlib.sha256(data).hexdigest().upper()}
        with self.fake_download(data):
            path = kuake.install(cfg, self.dir)
        self.assertTrue(path.stat().st_mode & 0o111)
        self.assertEqual(sorted(p.name for p in (self.dir / "bin").iterdir()), ["k"])

    def test_good_existing_binary_needs_no_network(self):
        data = b"binary"
        (self.dir / "bin").mkdir()
        (self.dir / "bin" / "k").write_bytes(data)
        cfg = {"binary": "bin/k", "url": "https://example.invalid/k", "sha256": hashlib.sha256(data).hexdigest()}
        with mock.patch.object(kuake.urllib.request, "urlopen", side_effect=AssertionError("network")):
            kuake.install(cfg, self.dir)

    def test_tampered_existing_binary_warns_and_redownloads(self):
        data = b"binary"
        (self.dir / "bin").mkdir()
        (self.dir / "bin" / "k").write_bytes(b"tampered")
        cfg = {"binary": "bin/k", "url": "https://example.invalid/k", "sha256": hashlib.sha256(data).hexdigest()}
        with self.fake_download(data), mock.patch("sys.stderr") as err:
            kuake.install(cfg, self.dir)
        self.assertIn("warning", "".join(c.args[0] for c in err.write.call_args_list))
        self.assertEqual((self.dir / "bin" / "k").read_bytes(), data)


class Platform(unittest.TestCase):
    BUILDS = {
        "linux-amd64": {"url": "https://example.invalid/linux-amd64", "sha256": "a" * 64},
        "linux-arm64": {"url": "https://example.invalid/linux-arm64", "sha256": "b" * 64},
        "darwin-amd64": {"url": "https://example.invalid/darwin-amd64", "sha256": "c" * 64},
        "windows-amd64": {"url": "https://example.invalid/windows-amd64.exe", "sha256": "d" * 64},
    }
    EXAMPLE = {"version": "v2", "binary": "bin/kuake-v2", "builds": BUILDS, "fallback": {"darwin-arm64": "darwin-amd64"}}
    OLD = {"version": "v1", "binary": "bin/kuake-v1", "url": "https://example.invalid/old", "sha256": "e" * 64}

    def cfg(self, **extra):
        return {"version": "v1", "binary": "bin/k", "builds": self.BUILDS, **extra}

    def pick(self, cfg, key, example=None):
        return kuake.select_build(cfg, key, self.EXAMPLE if example is None else example)

    def test_platform_names(self):
        for system, machine, key in (("Linux", "x86_64", "linux-amd64"), ("Linux", "aarch64", "linux-arm64"),
                                     ("Darwin", "arm64", "darwin-arm64"), ("Darwin", "x86_64", "darwin-amd64"),
                                     ("Windows", "AMD64", "windows-amd64"), ("Windows", "ARM64", "windows-arm64")):
            self.assertEqual(kuake.platform_key(system, machine), key)

    def test_unknown_platform_is_a_clear_message(self):
        with self.assertRaises(SystemExit) as e:
            kuake.platform_key("FreeBSD", "x86_64")
        self.assertIn("no build", str(e.exception))
        with self.assertRaises(SystemExit):
            kuake.platform_key("Linux", "riscv64")

    def test_picks_build_for_platform(self):
        got = self.pick(self.cfg(), "linux-arm64")
        self.assertEqual((got["url"], got["sha256"], got["binary"]), (self.BUILDS["linux-arm64"]["url"], "b" * 64, "bin/k"))

    def test_windows_binary_gets_exe(self):
        self.assertEqual(self.pick(self.cfg(), "windows-amd64")["binary"], "bin/k.exe")

    def test_fallback_applies_only_on_its_platform(self):
        cfg = self.cfg(fallback={"darwin-arm64": "darwin-amd64"})
        self.assertEqual(self.pick(cfg, "darwin-arm64")["sha256"], "c" * 64)
        self.assertEqual(self.pick(cfg, "linux-amd64")["sha256"], "a" * 64)
        self.assertEqual(self.pick(cfg, "linux-arm64")["sha256"], "b" * 64)

    def test_fallback_from_example_when_config_has_none(self):
        self.assertEqual(self.pick(self.cfg(), "darwin-arm64")["sha256"], "c" * 64)

    def test_missing_build_names_what_exists(self):
        with self.assertRaises(SystemExit) as e:
            self.pick(self.cfg(fallback={}), "darwin-arm64")
        msg = str(e.exception)
        self.assertIn("no darwin-arm64 build", msg)
        self.assertIn("linux-amd64", msg)
        self.assertIn('"darwin-arm64" = "darwin-amd64"', msg)
        with self.assertRaises(SystemExit) as e:
            self.pick(self.cfg(), "windows-arm64")
        self.assertIn("no windows-arm64 build", str(e.exception))

    def test_old_config_unchanged_on_linux_amd64(self):
        self.assertEqual(self.pick(self.OLD, "linux-amd64"), self.OLD)

    def test_old_config_elsewhere_uses_example_builds(self):
        got = self.pick(self.OLD, "linux-arm64")
        self.assertEqual((got["url"], got["sha256"], got["binary"]), (self.BUILDS["linux-arm64"]["url"], "b" * 64, "bin/kuake-v2"))
        self.assertEqual(self.pick(self.OLD, "darwin-arm64")["sha256"], "c" * 64)
        self.assertEqual(self.pick(self.OLD, "windows-amd64")["binary"], "bin/kuake-v2.exe")

    def test_old_config_with_no_example_build_is_a_clear_message(self):
        with self.assertRaises(SystemExit) as e:
            self.pick(self.OLD, "darwin-arm64", {**self.EXAMPLE, "fallback": {}})
        self.assertIn("no darwin-arm64 build", str(e.exception))
        with self.assertRaises(SystemExit) as e:
            self.pick(self.OLD, "linux-arm64", {})
        self.assertIn("no linux-arm64 build", str(e.exception))

    def test_config_builds_win_over_example(self):
        mine = {"linux-arm64": {"url": "https://example.invalid/mine", "sha256": "f" * 64}}
        self.assertEqual(self.pick(self.cfg(builds=mine), "linux-arm64")["sha256"], "f" * 64)

    def test_example_config(self):
        import tomllib
        with open(Path(__file__).resolve().parent.parent / "config.example.toml", "rb") as f:
            cfg = tomllib.load(f)["kuake"]
        got = kuake.select_build(cfg, "linux-amd64", {})
        self.assertTrue(got["url"].endswith("kuake-v1.6.0-linux-amd64"))
        self.assertEqual(got["sha256"], "a1268cf900d3147ee8520859ea3ba6144bf8eae3579d6f1d74cb54fadafd33df")
        self.assertEqual(got["binary"], "bin/kuake-v1.6.0")
        self.assertTrue(kuake.select_build(cfg, "darwin-arm64", {})["url"].endswith("darwin-amd64"))
        self.assertEqual(kuake.load_example(), cfg)

    def test_install_downloads_this_platforms_build(self):
        data = b"binary"
        builds = {"linux-arm64": {"url": "https://example.invalid/arm", "sha256": hashlib.sha256(data).hexdigest()}}
        base = Path(tempfile.mkdtemp(dir="/tmp", prefix="kuaketest-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(base)], check=True)
        fake = mock.MagicMock()
        fake.__enter__.return_value.read.side_effect = [data, b""]
        with mock.patch.object(kuake, "platform_key", return_value="linux-arm64"), \
             mock.patch.object(kuake.urllib.request, "urlopen", return_value=fake) as urlopen:
            path = kuake.install({"version": "v1", "binary": "bin/k", "builds": builds, "fallback": {}}, base)
        self.assertEqual(urlopen.call_args.args[0], "https://example.invalid/arm")
        self.assertEqual(path.read_bytes(), data)


class StartFailure(unittest.TestCase):
    def run_main(self, machine):
        err = io.StringIO()
        with mock.patch.object(kuake, "load_config", return_value={}), \
             mock.patch.object(kuake, "install", return_value=Path("/bin/kuake-v1")), \
             mock.patch.object(kuake.subprocess, "run", side_effect=OSError(86, "Bad CPU type in executable")), \
             mock.patch.object(kuake.platform, "system", return_value=machine[0]), \
             mock.patch.object(kuake.platform, "machine", return_value=machine[1]), \
             mock.patch("sys.stderr", err):
            rc = kuake.main(["list", "/"])
        return rc, err.getvalue()

    def test_no_traceback_and_rosetta_hint_on_apple_silicon(self):
        rc, err = self.run_main(("Darwin", "arm64"))
        self.assertEqual(rc, 1)
        self.assertIn("could not start kuake-v1", err)
        self.assertIn("softwareupdate --install-rosetta", err)

    def test_no_rosetta_hint_elsewhere(self):
        rc, err = self.run_main(("Linux", "x86_64"))
        self.assertEqual(rc, 1)
        self.assertIn("Bad CPU type", err)
        self.assertNotIn("rosetta", err)

if __name__ == "__main__":
    unittest.main()
