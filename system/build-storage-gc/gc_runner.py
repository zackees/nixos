#!/usr/bin/env -S uv run --no-project --quiet --python-preference only-managed --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Hourly workstation build-storage garbage collector (#78).

Coordinates native collectors (clud, soldr, bosn, docker, uv) and adds a
disk-pressure tier when `/` free space falls below a configurable floor so
multi-agent build bursts cannot exhaust the root NVMe before 3-day retention
windows fire.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import fnmatch
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

DEFAULT_PRESSURE_FLOOR_GIB = 250.0
DEFAULT_SCRATCH_IDLE_HOURS = 12.0
UV_PRUNE_TIMEOUT_SECS = 20

# Explicit /tmp agent build-scratch patterns eligible ONLY under disk pressure
# when idle (> idle_hours) and unreferenced by any live process.
TMP_SCRATCH_PATTERNS: tuple[str, ...] = (
    "soldr*",
    "clud-*",
    "dep*-build",
    "zccache-*",
    "ghd-*",
    "cli*prof",
    "cli*lab",
    "cli*check",
    "cli*verify",
    "z-env*",
    "signal-*",
    "forge-postdeploy.*",
    "forge-ci-*",
    "fbuild-install-*",
    "obs-*-checklist",
)

# Protected /tmp prefixes never touched under any circumstance.
TMP_PROTECTED_PREFIXES: tuple[str, ...] = (
    "systemd-private-",
    "kernal-",
    ".X11-unix",
    ".ICE-unix",
    ".XIM-unix",
    ".font-unix",
    "tmux-",
    "ssh-",
    "pulse-",
)

# Explicit ad-hoc ~/.cache scratch patterns left by agent test/validation runs.
CACHE_SCRATCH_PATTERNS: tuple[str, ...] = (
    "soldr-main-*",
    "soldr-clud-*",
    "soldr-local-gate",
    "clud-*-test-tmp",
    "obs*-soldr*",
)


@dataclass(frozen=True)
class CollectorStep:
    name: str
    argv: list[str]
    timeout_secs: int | None = None
    best_effort: bool = False
    env_remove: tuple[str, ...] = ()


@dataclass(frozen=True)
class CollectorPlan:
    pressure: bool
    free_gib: float
    pressure_floor_gib: float
    steps: list[CollectorStep]


@dataclass
class ScratchSweepResult:
    candidates: list[Path] = field(default_factory=list)
    removed: list[Path] = field(default_factory=list)
    skipped_active: list[Path] = field(default_factory=list)
    skipped_recent: list[Path] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)


def root_free_gib(path: str = "/") -> float:
    st = os.statvfs(path)
    return (st.f_bavail * st.f_frsize) / (1024**3)


def resolve_clud_version_binary(home: Path) -> str | None:
    """Resolve the newest usable clud image binary, preferring a live daemon."""
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            exe = Path(os.readlink(proc / "exe"))
        except OSError:
            continue
        if exe.name == "clud" and "state/versions" in str(exe) and os.access(exe, os.X_OK):
            return str(exe)

    versions = home / ".clud/state/versions"
    if not versions.is_dir():
        return None
    candidates: list[tuple[float, Path]] = []
    for image in versions.glob("*/image/clud"):
        try:
            mtime = image.stat().st_mtime
        except OSError:
            continue
        if not os.access(image, os.X_OK):
            continue
        try:
            rc = subprocess.run(
                [str(image), "--version"],
                capture_output=True,
                timeout=5,
                check=False,
            ).returncode
        except (OSError, subprocess.SubprocessError):
            continue
        if rc == 0:
            candidates.append((mtime, image))
    if not candidates:
        return None
    return str(max(candidates)[1])


def discover_tools(home: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for name in ("clud", "soldr", "bosn", "docker", "uv"):
        resolved = shutil.which(name)
        if resolved:
            found[name] = resolved
    clud_tmp = resolve_clud_version_binary(home)
    if clud_tmp:
        found["clud_tmp"] = clud_tmp
    return found


def build_collector_plan(
    *,
    home: Path,
    tools: dict[str, str],
    free_gib: float,
    pressure_floor_gib: float,
) -> CollectorPlan:
    pressure = free_gib < pressure_floor_gib
    steps: list[CollectorStep] = []

    if clud := tools.get("clud"):
        steps.append(CollectorStep("clud-trash", [clud, "gc", "prune", "trash"]))
        steps.append(CollectorStep("clud-worktree", [clud, "gc", "prune", "worktree"]))
        steps.append(CollectorStep("clud-uv-cache", [clud, "gc", "prune", "uv-cache"]))

    if soldr := tools.get("soldr"):
        older_than = "12h" if pressure else "3d"
        steps.append(
            CollectorStep(
                "soldr-targets",
                [soldr, "gc", "purge", "--all", "--older-than", older_than],
            )
        )

    if bosn := tools.get("bosn"):
        ttl = "86400" if pressure else "604800"
        steps.append(
            CollectorStep(
                "bosn-owned",
                [
                    bosn,
                    "gc",
                    "owned",
                    "--state-dir",
                    str(home / ".local/state/bosn"),
                    "--container-ttl-secs",
                    "86400",
                    "--volume-ttl-secs",
                    ttl,
                    "--image-ttl-secs",
                    ttl,
                    "--apply",
                    "--yes",
                    "--json",
                ],
            )
        )

    if docker := tools.get("docker"):
        until = "1h" if pressure else "24h"
        steps.append(
            CollectorStep(
                "docker-builder",
                [docker, "builder", "prune", "-a", "-f", "--filter", f"until={until}"],
                best_effort=True,
            )
        )
        steps.append(
            CollectorStep(
                "docker-images",
                [docker, "image", "prune", "-f", "--filter", f"until={until}"],
                best_effort=True,
            )
        )
        # Never -a on images or volumes (#92). "Unused" means "no container
        # right now", which is true of a build between two `docker run --rm -v`
        # steps, and image `until` is creation time, not last use. Without -a
        # only dangling images and anonymous volumes go; named volumes and
        # tagged images belong to whoever made them (bosn's own: bosn-owned).
        steps.append(
            CollectorStep(
                "docker-volumes",
                [docker, "volume", "prune", "-f"],
                best_effort=True,
            )
        )

    if uv := tools.get("uv"):
        # Never pass --force; if an active build holds ~/.cache/uv/.lock,
        # time out quickly and leave the cache for the next hourly pass.
        # Strip UV_CACHE_DIR so `uv cache prune` targets shared ~/.cache/uv
        # rather than build-storage-gc's own isolated script cache.
        steps.append(
            CollectorStep(
                "uv-cache-prune",
                [uv, "cache", "prune"],
                timeout_secs=UV_PRUNE_TIMEOUT_SECS,
                best_effort=True,
                env_remove=("UV_CACHE_DIR",),
            )
        )

    if clud_tmp := tools.get("clud_tmp"):
        steps.append(
            CollectorStep("clud-tmp", [clud_tmp, "--no-daemon", "gc", "prune", "tmp"])
        )

    return CollectorPlan(
        pressure=pressure,
        free_gib=free_gib,
        pressure_floor_gib=pressure_floor_gib,
        steps=steps,
    )


def collect_active_process_markers(self_pid: int | None = None) -> set[str]:
    """Return paths and command-line blobs from live processes for safety checks."""
    if self_pid is None:
        self_pid = os.getpid()
    markers: set[str] = set()
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return markers
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        if int(entry.name) == self_pid:
            continue
        try:
            cwd = os.readlink(entry / "cwd")
            if cwd:
                markers.add(cwd)
        except OSError:
            pass
        try:
            raw = (entry / "cmdline").read_bytes()
            if raw:
                markers.add(raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore"))
        except OSError:
            pass
    return markers


def _matches_any(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in patterns)


def _newest_mtime(path: Path, max_entries: int = 200_000) -> float | None:
    """Return newest mtime in `path` without following symlinks, or None if unreadable."""
    try:
        st = path.lstat()
    except OSError:
        return None
    newest = st.st_mtime
    if not path.is_dir() or path.is_symlink():
        return newest

    seen = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    seen += 1
                    if seen > max_entries:
                        return None
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        return None
                    if est.st_mtime > newest:
                        newest = est.st_mtime
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
        except OSError:
            return None
    return newest


def _is_referenced(path: Path, active_markers: set[str]) -> bool:
    needle = str(path)
    return any(needle in marker for marker in active_markers)


def _remove_tree_safely(path: Path) -> None:
    """Remove a directory tree without following symlinks, fixing owned 0555 dirs."""
    if path.is_symlink() or not path.is_dir():
        path.unlink()
        return

    def on_exc(fn, failed_path: str, _exc: BaseException) -> None:
        parent = os.path.dirname(failed_path)
        for target in (parent, failed_path):
            try:
                st = os.lstat(target)
                if not os.path.islink(target) and st.st_uid == os.getuid():
                    os.chmod(target, st.st_mode | 0o700)
            except OSError:
                pass
        fn(failed_path)

    shutil.rmtree(path, onexc=on_exc)


def sweep_idle_scratch(
    *,
    tmp_root: Path,
    cache_root: Path,
    active_markers: set[str],
    idle_hours: float,
    now: float,
    dry_run: bool,
    uid: int,
) -> ScratchSweepResult:
    result = ScratchSweepResult()
    cutoff = now - idle_hours * 3600.0

    roots: list[tuple[Path, tuple[str, ...], tuple[str, ...]]] = [
        (tmp_root, TMP_SCRATCH_PATTERNS, TMP_PROTECTED_PREFIXES),
        (cache_root, CACHE_SCRATCH_PATTERNS, ()),
    ]

    for root, allow_patterns, protected_prefixes in roots:
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if any(name.startswith(pref) for pref in protected_prefixes):
                continue
            if not _matches_any(name, allow_patterns):
                continue
            try:
                st = entry.lstat()
            except OSError:
                continue
            if st.st_uid != uid or entry.is_symlink() or not entry.is_dir():
                continue
            if _is_referenced(entry, active_markers):
                result.skipped_active.append(entry)
                continue
            newest = _newest_mtime(entry)
            if newest is None or newest > cutoff:
                result.skipped_recent.append(entry)
                continue
            result.candidates.append(entry)
            if dry_run:
                continue
            try:
                _remove_tree_safely(entry)
                result.removed.append(entry)
            except OSError as exc:
                result.failed.append((entry, str(exc)))

    return result


def run_step(step: CollectorStep, dry_run: bool) -> int:
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    cmd_str = " ".join(step.argv)
    print(f"\n[{ts}] [{step.name}] Running {cmd_str}", flush=True)
    if dry_run:
        print(f"[{step.name}] (dry-run skipped)", flush=True)
        return 0
    env = None
    if step.env_remove:
        env = {k: v for k, v in os.environ.items() if k not in step.env_remove}
    try:
        proc = subprocess.run(
            step.argv,
            timeout=step.timeout_secs,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(
            f"[{step.name}] Timed out after {step.timeout_secs}s (likely lock held); skipping",
            file=sys.stderr,
            flush=True,
        )
        return 0 if step.best_effort else 1
    except OSError as exc:
        print(f"[{step.name}] Failed to launch: {exc}", file=sys.stderr, flush=True)
        return 0 if step.best_effort else 1

    if proc.returncode != 0:
        if step.best_effort:
            print(
                f"[{step.name}] Best-effort collector exited {proc.returncode}; continuing",
                file=sys.stderr,
                flush=True,
            )
            return 0
        print(
            f"[{step.name}] Collector failed with exit status {proc.returncode}",
            file=sys.stderr,
            flush=True,
        )
        return proc.returncode
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Workstation build-storage GC")
    parser.add_argument("--dry-run", action="store_true", help="Plan without mutating")
    parser.add_argument(
        "--pressure-floor-gib",
        type=float,
        default=float(
            os.environ.get("BUILD_STORAGE_GC_PRESSURE_GIB", DEFAULT_PRESSURE_FLOOR_GIB)
        ),
        help="Free GiB on / below which pressure mode activates",
    )
    parser.add_argument(
        "--scratch-idle-hours",
        type=float,
        default=DEFAULT_SCRATCH_IDLE_HOURS,
        help="Minimum idle age (hours) before pressure scratch sweep removes a dir",
    )
    parser.add_argument(
        "--sweep-scratch",
        action="store_true",
        help="Run the idle scratch sweeper even outside pressure mode",
    )
    args = parser.parse_args(argv)

    home = Path.home()
    free_before = root_free_gib("/")
    tools = discover_tools(home)
    plan = build_collector_plan(
        home=home,
        tools=tools,
        free_gib=free_before,
        pressure_floor_gib=args.pressure_floor_gib,
    )

    mode = "PRESSURE" if plan.pressure else "normal"
    print(
        f"build-storage-gc: mode={mode} free={free_before:.1f} GiB "
        f"(floor={plan.pressure_floor_gib:.1f} GiB) steps={len(plan.steps)}",
        flush=True,
    )

    status = 0
    for step in plan.steps:
        if run_step(step, dry_run=args.dry_run) != 0:
            status = 1

    if plan.pressure or args.sweep_scratch:
        active = collect_active_process_markers()
        sweep = sweep_idle_scratch(
            tmp_root=Path("/tmp"),
            cache_root=home / ".cache",
            active_markers=active,
            idle_hours=args.scratch_idle_hours,
            now=time.time(),
            dry_run=args.dry_run,
            uid=os.getuid(),
        )
        print(
            f"scratch-sweep: candidates={len(sweep.candidates)} "
            f"removed={len(sweep.removed)} skipped_active={len(sweep.skipped_active)} "
            f"skipped_recent={len(sweep.skipped_recent)} failed={len(sweep.failed)}",
            flush=True,
        )
        for path in sweep.removed:
            print(f"  removed: {path}", flush=True)
        for path, err in sweep.failed:
            print(f"  failed: {path}: {err}", file=sys.stderr, flush=True)

    free_after = root_free_gib("/")
    print(
        f"build-storage-gc: done free_before={free_before:.1f} GiB "
        f"free_after={free_after:.1f} GiB delta={free_after - free_before:+.1f} GiB",
        flush=True,
    )
    subprocess.run(["df", "-h", "/"], check=False)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
