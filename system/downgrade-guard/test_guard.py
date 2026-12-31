"""RED -> GREEN tests for system/downgrade-guard/nixos-rebuild-guard.sh.

    python3 -m unittest system/downgrade-guard/test_guard.py

Also executed inside the Nix build of system/downgrade-guard.nix.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

GUARD = Path(__file__).resolve().parent / "nixos-rebuild-guard.sh"


def init_git_repo(path: Path, commit_ts: int, label: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_AUTHOR_DATE": f"{commit_ts} +0000",
        "GIT_COMMITTER_DATE": f"{commit_ts} +0000",
    }
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, env=env)
    (path / "flake.nix").write_text(f"# {label}\n")
    subprocess.run(["git", "add", "flake.nix"], cwd=path, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", label], cwd=path, check=True, env=env)


class DowngradeGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.canonical = self.root / "nixos"
        self.stale = self.root / "zackees" / "nixos"
        init_git_repo(self.canonical, 1798500000, "canonical-new")
        init_git_repo(self.stale, 1797200000, "stale-old")

        self.meta = self.root / "nixos-config-meta.json"
        self.meta.write_text(json.dumps({
            "lastModified": 1798400000,
            "rev": "2fa0579",
            "canonicalRepo": str(self.canonical),
            "host": "nixos",
        }))

        self.fake_real = self.root / "fake-nixos-rebuild"
        self.called_log = self.root / "called.txt"
        bash_bin = shutil.which("bash") or "/bin/sh"
        self.fake_real.write_text(
            f"#!{bash_bin}\nprintf '%s\\n' \"$*\" > {self.called_log}\nexit 0\n"
        )
        self.fake_real.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def run_guard(self, args, cwd=None, extra_env=None):
        env = {
            **os.environ,
            "NIXOS_GUARD_REAL_BIN": str(self.fake_real),
            "NIXOS_GUARD_META_FILE": str(self.meta),
            "NIXOS_GUARD_CANONICAL_REPO": str(self.canonical),
            "NIXOS_GUARD_HOST": "nixos",
        }
        env.pop("NIXOS_ALLOW_DOWNGRADE", None)
        env.pop("NIXOS_ALLOW_NON_CANONICAL", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(GUARD), *args],
            cwd=cwd or self.canonical,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_refuses_stale_non_canonical_switch(self):
        res = self.run_guard(["switch", "--flake", f"{self.stale}#nixos"])
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("non-canonical", res.stderr.lower())
        self.assertIn("older than active", res.stderr.lower())
        self.assertFalse(self.called_log.exists(), "must not invoke real nixos-rebuild")

    def test_refuses_older_commit_even_in_canonical_repo(self):
        older = self.root / "canonical-older"
        init_git_repo(older, 1797200000, "older")
        res = self.run_guard(
            ["switch", "--flake", ".#nixos"],
            cwd=older,
            extra_env={"NIXOS_GUARD_CANONICAL_REPO": str(older)},
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("older than active", res.stderr.lower())
        self.assertFalse(self.called_log.exists())

    def test_allows_canonical_forward_switch(self):
        res = self.run_guard(["switch", "--flake", ".#nixos"], cwd=self.canonical)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.called_log.exists())
        self.assertIn("switch --flake .#nixos", self.called_log.read_text())

    def test_allows_rollback_without_override(self):
        res = self.run_guard(["switch", "--rollback"], cwd=self.stale)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.called_log.exists())

    def test_allows_explicit_override_env(self):
        res = self.run_guard(
            ["switch", "--flake", f"{self.stale}#nixos"],
            extra_env={"NIXOS_ALLOW_DOWNGRADE": "1"},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.called_log.exists())

    def test_allows_other_host_target_passthrough(self):
        res = self.run_guard(["build", "--flake", f"{self.stale}#dell-fsx3mn2"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.called_log.exists())

    def test_warns_but_allows_readonly_build_on_stale_repo(self):
        res = self.run_guard(["build", "--flake", f"{self.stale}#nixos"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("warning", res.stderr.lower())
        self.assertTrue(self.called_log.exists())

    def test_handles_equals_flake_syntax_and_path_prefix(self):
        res = self.run_guard([f"--flake=path:{self.stale}#nixos", "boot"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("non-canonical", res.stderr.lower())
        self.assertFalse(self.called_log.exists())


if __name__ == "__main__":
    unittest.main()
