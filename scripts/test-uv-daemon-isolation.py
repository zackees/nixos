#!/usr/bin/env -S uv run --no-project --quiet --python-preference only-managed --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Verify always-on NixOS user daemons isolate UV_CACHE_DIR (#77).

Any long-lived user daemon launched through `uv run --script` without an
isolated `UV_CACHE_DIR` holds `~/.cache/uv/.lock` from login to logout,
blocking `uv cache prune` permanently.
"""

from __future__ import annotations

from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent

# Each entry maps a module file to a regex matching the unit/wrapper block
# that launches a long-lived `uv run --script` user daemon.
ALWAYS_ON_DAEMONS: list[tuple[str, str]] = [
    ("system/go-runner.nix", "systemd.user.services.go-runner"),
    ("system/kitty-worker.nix", "systemd.user.services.kitty-worker"),
    ("system/cpu-heatmap.nix", "cpu-heatmap"),
    ("system/configuration.nix", "voxtypeDucking = pkgs.writeShellScriptBin"),
    ("system/build-storage-gc.nix", "build-storage-gc"),
    ("system/zoom-guard.nix", "zoom-guard"),
]


def check_daemon_isolation(repo_root: Path) -> list[str]:
    failures: list[str] = []
    for rel_path, marker in ALWAYS_ON_DAEMONS:
        path = repo_root / rel_path
        if not path.is_file():
            failures.append(f"{rel_path}: missing file")
            continue
        text = path.read_text(encoding="utf-8")
        idx = text.find(marker)
        if idx == -1:
            failures.append(f"{rel_path}: marker {marker!r} not found")
            continue
        # Inspect the module file (or bounded window inside configuration.nix).
        if rel_path == "system/configuration.nix":
            window = text[max(0, idx - 200) : idx + 2500]
        else:
            window = text
        if "UV_CACHE_DIR" not in window:
            failures.append(
                f"{rel_path}: {marker} launches uv without isolating UV_CACHE_DIR"
            )
            continue
        # Ensure it doesn't point back at the shared ~/.cache/uv root.
        if re.search(r'UV_CACHE_DIR\s*=\s*"[^"]*\.cache/uv/?["\s]', window):
            failures.append(
                f"{rel_path}: {marker} sets UV_CACHE_DIR to shared ~/.cache/uv"
            )
    return failures


def main() -> int:
    failures = check_daemon_isolation(REPO_ROOT)
    if failures:
        for msg in failures:
            print(f"FAIL: {msg}", file=sys.stderr)
        return 1
    print(f"PASS: all {len(ALWAYS_ON_DAEMONS)} always-on uv daemons isolate UV_CACHE_DIR")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
