#!/usr/bin/env python3
"""Stdlib unit tests for build-storage-gc (runs inside the Nix build sandbox)."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import time
import unittest

import gc_runner


class TestBuildStorageGc(unittest.TestCase):
    def test_plan_normal_vs_pressure_modes(self) -> None:
        tools = {
            "clud": "/bin/clud",
            "soldr": "/bin/soldr",
            "bosn": "/bin/bosn",
            "docker": "/bin/docker",
            "uv": "/bin/uv",
            "clud_tmp": "/state/versions/v1/image/clud",
        }
        normal = gc_runner.build_collector_plan(
            home=Path("/home/niteris"),
            tools=tools,
            free_gib=400.0,
            pressure_floor_gib=250.0,
        )
        pressure = gc_runner.build_collector_plan(
            home=Path("/home/niteris"),
            tools=tools,
            free_gib=180.0,
            pressure_floor_gib=250.0,
        )

        self.assertFalse(normal.pressure)
        self.assertTrue(pressure.pressure)

        normal_cmds = [step.argv for step in normal.steps]
        pressure_cmds = [step.argv for step in pressure.steps]

        self.assertIn(
            ["/bin/soldr", "gc", "purge", "--all", "--older-than", "3d"],
            normal_cmds,
        )
        self.assertIn(
            ["/bin/soldr", "gc", "purge", "--all", "--older-than", "12h"],
            pressure_cmds,
        )
        self.assertIn(
            ["/bin/docker", "builder", "prune", "-a", "-f", "--filter", "until=24h"],
            normal_cmds,
        )
        self.assertIn(
            ["/bin/docker", "builder", "prune", "-a", "-f", "--filter", "until=1h"],
            pressure_cmds,
        )
        self.assertIn(
            ["/bin/docker", "image", "prune", "-f", "--filter", "until=24h"],
            normal_cmds,
        )
        self.assertIn(
            ["/bin/docker", "image", "prune", "-f", "--filter", "until=1h"],
            pressure_cmds,
        )
        self.assertIn(["/bin/docker", "volume", "prune", "-f"], normal_cmds)
        self.assertIn(["/bin/docker", "volume", "prune", "-f"], pressure_cmds)
        self.assertIn(["/bin/clud", "gc", "prune", "uv-cache"], normal_cmds)
        self.assertIn(["/bin/uv", "cache", "prune"], normal_cmds)
        # Never pass --force to uv cache prune automatically, and strip UV_CACHE_DIR
        # so it prunes the shared ~/.cache/uv rather than build-storage-gc's isolated cache.
        uv_steps = [s for s in normal.steps if s.name == "uv-cache-prune"]
        self.assertEqual(len(uv_steps), 1)
        self.assertNotIn("--force", uv_steps[0].argv)
        self.assertIn("UV_CACHE_DIR", uv_steps[0].env_remove)

    def test_no_step_removes_named_volumes_or_tagged_images(self) -> None:
        # zackees/nixos#92: a build between two `docker run --rm -v` steps has no
        # container, so `volume prune -a` / `image prune -a` took its volumes and
        # local tags. Without -a: anonymous volumes and dangling images only.
        for free_gib in (400.0, 180.0):
            plan = gc_runner.build_collector_plan(
                home=Path("/home/niteris"),
                tools={"docker": "/bin/docker"},
                free_gib=free_gib,
                pressure_floor_gib=250.0,
            )
            for step in plan.steps:
                if step.argv[1] not in ("volume", "image", "system"):
                    continue
                self.assertNotEqual(step.argv[1], "system", step.argv)
                self.assertEqual(step.argv[2], "prune", step.argv)
                for arg in step.argv[3:]:
                    self.assertNotEqual(arg, "--all", step.argv)
                    if arg.startswith("-") and not arg.startswith("--"):
                        self.assertNotIn("a", arg, step.argv)

    def test_missing_optional_tools_are_skipped_cleanly(self) -> None:
        plan = gc_runner.build_collector_plan(
            home=Path("/home/niteris"),
            tools={"clud": "/bin/clud"},
            free_gib=300.0,
            pressure_floor_gib=250.0,
        )
        names = [step.name for step in plan.steps]
        self.assertEqual(names, ["clud-trash", "clud-worktree", "clud-uv-cache"])

    def test_scratch_sweeper_safety_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tmp_dir = root / "tmp"
            cache_dir = root / "cache"
            protected_target = root / "real_rustup"
            tmp_dir.mkdir()
            cache_dir.mkdir()
            protected_target.mkdir()
            (protected_target / "keep.txt").write_text("do-not-delete")

            now = time.time()
            old_ts = now - 20 * 3600
            fresh_ts = now - 600

            # 1. Stale idle scratch dir with a symlink pointing outside AND a 0555 subdir
            stale_tmp = tmp_dir / "soldr-4984-scoped-proof.abc"
            (stale_tmp / "ro").mkdir(parents=True)
            (stale_tmp / "ro" / "blob").write_text("x")
            os.symlink(protected_target, stale_tmp / "rustup-link")
            os.chmod(stale_tmp / "ro", 0o555)

            # 2. Fresh scratch dir (must survive)
            fresh_tmp = tmp_dir / "soldr-fresh"
            fresh_tmp.mkdir()
            (fresh_tmp / "data").write_text("fresh")

            # 3. Active scratch dir referenced by a live process (must survive)
            active_tmp = tmp_dir / "forge-postdeploy.LIVE"
            active_tmp.mkdir()
            (active_tmp / "work").write_text("running")

            # 4. Protected /tmp dir (must survive even if old)
            kernal_tmp = tmp_dir / "kernal-ABC123"
            kernal_tmp.mkdir()
            (kernal_tmp / "state").write_text("session")

            # 5. Stale ad-hoc ~/.cache scratch dir vs real cache dir
            stale_cache = cache_dir / "soldr-main-0.9.68"
            stale_cache.mkdir()
            (stale_cache / "blob").write_text("old")
            uv_cache = cache_dir / "uv"
            uv_cache.mkdir()
            (uv_cache / "blob").write_text("precious")

            def backdate(path: Path, ts: float) -> None:
                for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
                    dp = Path(dirpath)
                    for name in filenames + dirnames:
                        fp = dp / name
                        if fp.is_symlink():
                            os.utime(fp, (ts, ts), follow_symlinks=False)
                        elif not fp.is_dir():
                            os.utime(fp, (ts, ts))
                    os.utime(dp, (ts, ts))

            os.chmod(stale_tmp / "ro", 0o700)
            backdate(stale_tmp, old_ts)
            os.chmod(stale_tmp / "ro", 0o555)
            backdate(active_tmp, old_ts)
            backdate(kernal_tmp, old_ts)
            backdate(stale_cache, old_ts)
            backdate(uv_cache, old_ts)
            backdate(fresh_tmp, fresh_ts)

            # Dry-run must remove nothing.
            dry = gc_runner.sweep_idle_scratch(
                tmp_root=tmp_dir,
                cache_root=cache_dir,
                active_markers={str(active_tmp)},
                idle_hours=12.0,
                now=now,
                dry_run=True,
                uid=os.getuid(),
            )
            self.assertEqual(sorted(p.name for p in dry.candidates), [
                "soldr-4984-scoped-proof.abc",
                "soldr-main-0.9.68",
            ])
            self.assertTrue(stale_tmp.exists())
            self.assertTrue(stale_cache.exists())

            # Real sweep removes only the two idle stale scratch dirs.
            res = gc_runner.sweep_idle_scratch(
                tmp_root=tmp_dir,
                cache_root=cache_dir,
                active_markers={str(active_tmp)},
                idle_hours=12.0,
                now=now,
                dry_run=False,
                uid=os.getuid(),
            )
            self.assertEqual(res.failed, [])
            self.assertEqual(sorted(p.name for p in res.removed), [
                "soldr-4984-scoped-proof.abc",
                "soldr-main-0.9.68",
            ])
            self.assertFalse(stale_tmp.exists())
            self.assertFalse(stale_cache.exists())
            # Protected target of symlink is completely untouched!
            self.assertTrue((protected_target / "keep.txt").is_file())
            self.assertEqual((protected_target / "keep.txt").read_text(), "do-not-delete")
            # Fresh, active, kernal-*, and ~/.cache/uv all survived!
            self.assertTrue(fresh_tmp.exists())
            self.assertTrue(active_tmp.exists())
            self.assertTrue(kernal_tmp.exists())
            self.assertTrue(uv_cache.exists())


if __name__ == "__main__":
    unittest.main()
