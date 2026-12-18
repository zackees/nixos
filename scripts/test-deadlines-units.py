#!/usr/bin/env -S uv run --no-project --quiet --python-preference only-managed --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Verify the sticky-obligation wiring in a built system (zackees/nixos#86).

Tax and compliance deadlines live as VTODOs in ~/dev/obligations and are
surfaced by talos-bar's "Due" chip (talos-hq/talos-bar#64). This checks the
closure, so a rebuild that drops any piece fails here instead of silently
losing reminders:
  - talos-bar.service exports DEADLINES_REPO, so the chip finds the store.
  - deadlines-notify.service runs `talos-deadlines notify` from the talos-bar
    package, with its own timer: reminders must not depend on the bar.
  - deadlines-sync.service runs `talos-deadlines sync`, on a timer.
  - the talos-deadlines executable those units name actually exists.

Usage: scripts/test-deadlines-units.py [--root ./result]
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO = "/home/niteris/dev/obligations"


def unit(root: Path, name: str) -> str:
    path = root / "etc/systemd/user" / name
    if not path.exists():
        raise AssertionError(f"missing user unit {name}")
    return path.read_text(encoding="utf-8")


def exec_start(text: str) -> str:
    m = re.search(r"^ExecStart=(.*)$", text, re.M)
    if not m:
        raise AssertionError("unit has no ExecStart")
    return m.group(1).strip()


def check(root: Path) -> list[str]:
    errors: list[str] = []

    def expect(cond: bool, msg: str) -> None:
        if not cond:
            errors.append(msg)

    try:
        bar = unit(root, "talos-bar.service")
        expect(f'"DEADLINES_REPO={REPO}"' in bar or f"DEADLINES_REPO={REPO}" in bar,
               "talos-bar.service does not export DEADLINES_REPO")
    except AssertionError as e:
        errors.append(str(e))

    for svc, verb in (("deadlines-notify", "notify"), ("deadlines-sync", "sync")):
        try:
            text = unit(root, f"{svc}.service")
            cmd = exec_start(text)
            binary, _, args = cmd.partition(" ")
            expect(binary.endswith("/bin/talos-deadlines"), f"{svc} runs {binary}, not talos-deadlines")
            expect(args.split()[:1] == [verb], f"{svc} runs '{args}', expected '{verb}'")
            expect(Path(binary).exists(), f"{svc}: {binary} does not exist in the store")
            expect(f"DEADLINES_REPO={REPO}" in text, f"{svc} does not export DEADLINES_REPO")
            unit(root, f"{svc}.timer")
            expect((root / f"etc/systemd/user/timers.target.wants/{svc}.timer").exists(),
                   f"{svc}.timer is not wanted by timers.target")
        except AssertionError as e:
            errors.append(str(e))
    return errors


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", type=Path, default=Path("result"))
    args = ap.parse_args()
    errors = check(args.root.resolve())
    for e in errors:
        print(f"FAIL: {e}")
    if errors:
        return 1
    print("PASS: deadlines units wired")
    return 0


if __name__ == "__main__":
    sys.exit(main())
