#!/usr/bin/env -S uv run --no-project --quiet --python-preference only-managed --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Verify NixOS hermes-gateway and hermes-dashboard user units (#81).

Guards against the regressions that wedged Hermes on nixos-rebuild switch and
exit-75 reloads:
  - Both units must set X-RestartIfChanged=false so unrelated NixOS switches
    do not kill live Hermes turns/cron jobs when a store path in PATH changes.
  - hermes-gateway.service must match talos-hq/hermes-slim's exit-75 contract:
    RestartForceExitStatus=75, SuccessExitStatus=75, RestartPreventExitStatus=78
    (never 75!), and ExecStop running gateway.systemd_stop_mark.
  - hermes-dashboard.service must run from /home/niteris/dev/talos-hq/hermes-slim
    rather than the stale Nix store hermesPkg, and prevent restarts on exit 78.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys


HERMES_SLIM_DIR = "/home/niteris/dev/talos-hq/hermes-slim"
HOST_USER_SYSTEMD = Path.home() / ".config/systemd/user"


def parse_unit_lines(path: Path) -> list[str]:
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]


def check_units(etc_systemd_user: Path, *, check_live_dropins: bool = False) -> list[str]:
    failures: list[str] = []

    gw_path = etc_systemd_user / "hermes-gateway.service"
    dash_path = etc_systemd_user / "hermes-dashboard.service"
    for label, path in [("hermes-gateway.service", gw_path), ("hermes-dashboard.service", dash_path)]:
        if not path.is_file():
            failures.append(f"missing unit file: {path}")
    if failures:
        return failures

    gw_lines = parse_unit_lines(gw_path)
    gw_text = "\n".join(gw_lines)

    if "X-RestartIfChanged=false" not in gw_lines:
        failures.append("hermes-gateway.service missing X-RestartIfChanged=false")
    if "RestartForceExitStatus=75" not in gw_lines:
        failures.append("hermes-gateway.service missing RestartForceExitStatus=75")
    if "SuccessExitStatus=75" not in gw_lines:
        failures.append("hermes-gateway.service missing SuccessExitStatus=75")
    if "RestartPreventExitStatus=78" not in gw_lines:
        failures.append("hermes-gateway.service must set RestartPreventExitStatus=78 (not 75)")
    for line in gw_lines:
        if line.startswith("RestartPreventExitStatus=") and "75" in line.split("=", 1)[1]:
            failures.append(f"hermes-gateway.service parks exit 75: {line}")
    if not any(
        line.startswith("ExecStop=") and "gateway.systemd_stop_mark" in line
        for line in gw_lines
    ):
        failures.append("hermes-gateway.service missing ExecStop running gateway.systemd_stop_mark")
    if f"ExecStart={HERMES_SLIM_DIR}/.venv-desktop/bin/python -m hermes_cli.main gateway run" not in gw_lines:
        failures.append("hermes-gateway.service ExecStart does not point at hermes-slim")

    dash_lines = parse_unit_lines(dash_path)
    if "X-RestartIfChanged=false" not in dash_lines:
        failures.append("hermes-dashboard.service missing X-RestartIfChanged=false")
    if not any(
        line.startswith("ExecStart=")
        and line.startswith(f"ExecStart={HERMES_SLIM_DIR}/.venv-desktop/bin/python -m hermes_cli.main dashboard")
        for line in dash_lines
    ):
        failures.append("hermes-dashboard.service ExecStart does not run hermes-slim checkout")
    if f"WorkingDirectory={HERMES_SLIM_DIR}" not in dash_lines:
        failures.append("hermes-dashboard.service WorkingDirectory does not point at hermes-slim")
    if f'Environment="PYTHONPATH={HERMES_SLIM_DIR}"' not in dash_lines:
        failures.append("hermes-dashboard.service missing PYTHONPATH for hermes-slim")
    if "EnvironmentFile=/home/niteris/dev/hermes/.openrouter.env" not in dash_lines:
        failures.append("hermes-dashboard.service missing .openrouter.env EnvironmentFile")
    if "RestartPreventExitStatus=78" not in dash_lines:
        failures.append("hermes-dashboard.service missing RestartPreventExitStatus=78")
    if "hermes-agent-" in "\n".join(dash_lines):
        failures.append("hermes-dashboard.service still references stale Nix store hermes-agent package")

    if check_live_dropins:
        for unit in ("hermes-gateway.service.d", "hermes-dashboard.service.d"):
            dropin_dir = HOST_USER_SYSTEMD / unit
            if dropin_dir.is_dir():
                for conf in sorted(dropin_dir.glob("*.conf")):
                    text = conf.read_text(encoding="utf-8")
                    if "RestartPreventExitStatus=75" in text or "RestartForceExitStatus=" in text:
                        failures.append(f"stale conflicting drop-in still active: {conf}")
                    if conf.name in ("20-openrouter.conf", "90-hermes-slim.conf"):
                        failures.append(f"obsolete redundant drop-in still active: {conf}")

    _ = gw_text
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "result",
        help="NixOS system closure root containing etc/systemd/user (default: ./result)",
    )
    parser.add_argument(
        "--check-live-dropins",
        action="store_true",
        help="Also verify no stale ~/.config/systemd/user drop-ins shadow the NixOS units",
    )
    args = parser.parse_args()
    etc_systemd_user = args.root / "etc/systemd/user"
    failures = check_units(etc_systemd_user, check_live_dropins=args.check_live_dropins)
    if failures:
        for msg in failures:
            print(f"FAIL: {msg}", file=sys.stderr)
        return 1
    print(f"PASS: hermes-gateway and hermes-dashboard units verified under {etc_systemd_user}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
