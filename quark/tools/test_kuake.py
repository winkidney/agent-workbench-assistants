#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""Tests for kuake.py (no network, no kuake binary): uv run tools/test_kuake.py"""
import hashlib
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


if __name__ == "__main__":
    unittest.main()
