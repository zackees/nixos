#!/usr/bin/env -S uv run --no-project --quiet --python-preference only-managed --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Verify NixOS Hermes units, desktop launchers, session env, and go/hermes proxy (#81, #84).

Guards against regressions that wedge Hermes on nixos-rebuild switch, exit-75
reloads, competing launchers, or stale dashboard ports:
  - Both units must set X-RestartIfChanged=false so unrelated NixOS switches
    do not kill live Hermes turns/cron jobs when a store path in PATH changes.
  - Neither unit sets HERMES_MANAGED=nixos: /home/niteris/dev/hermes/{config.yaml,.env}
    are user-mutable (HERMES_MANAGED=nixos write-locks UI/API config edits with HTTP 409),
    while talos-hq/hermes-slim#252 natively detects /etc/systemd/user/hermes-gateway.service.
  - hermes-gateway.service must match talos-hq/hermes-slim's exit-75 contract:
    RestartForceExitStatus=75, SuccessExitStatus=75, RestartPreventExitStatus=78
    (never 75!), and ExecStop running gateway.systemd_stop_mark.
  - hermes-dashboard.service must run from /home/niteris/dev/talos-hq/hermes-slim
    rather than the stale Nix store hermesPkg, and prevent restarts on exit 78.
  - Only hermes-launcher.desktop may exist (executing linux-source-launch.mjs,
    never /nix/store/...-hermes-desktop); com.nousresearch.hermes.desktop and
    sw/bin/hermes-desktop must not be installed in the system closure.
  - sw/share/icons/hicolor/1024x1024/apps/hermes.png must remain present for
    the Plasma dev-launcher plasmoid.
  - etc/set-environment must export HERMES_HOME="/home/niteris/dev/hermes".
  - nginx's `go` virtual host must proxy go/hermes to 127.0.0.1:9119 (never 9120).
  - With --check-live-dropins, no ~/.config/systemd/user unit files or stale
    drop-ins may shadow /etc/systemd/user/hermes-{gateway,dashboard}.service.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys


HERMES_SLIM_DIR = "/home/niteris/dev/talos-hq/hermes-slim"
HERMES_HOME_DIR = "/home/niteris/dev/hermes"
SOURCE_LAUNCH_SCRIPT = f"{HERMES_SLIM_DIR}/apps/desktop/scripts/linux-source-launch.mjs"
HOST_USER_SYSTEMD = Path.home() / ".config/systemd/user"


def parse_unit_lines(path: Path) -> list[str]:
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]


def extract_nginx_server_blocks(config_text: str) -> list[str]:
    blocks: list[str] = []
    for match in re.finditer(r"\bserver\s*\{", config_text):
        start = match.start()
        brace_idx = config_text.find("{", start)
        depth = 0
        for idx in range(brace_idx, len(config_text)):
            ch = config_text[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(config_text[start : idx + 1])
                    break
    return blocks


def resolve_nginx_conf(root: Path) -> Path | None:
    direct = root / "etc/nginx/nginx.conf"
    if direct.is_file():
        return direct
    nginx_unit = root / "etc/systemd/system/nginx.service"
    if not nginx_unit.is_file():
        return None
    for line in parse_unit_lines(nginx_unit):
        if line.startswith("ExecStart="):
            match = re.search(r"-c\s+['\"]?([^'\"\s]+)['\"]?", line)
            if match:
                return Path(match.group(1))
    return None


def check_launcher_and_closure(root: Path) -> list[str]:
    failures: list[str] = []

    launcher_path = root / "sw/share/applications/hermes-launcher.desktop"
    if not launcher_path.is_file():
        failures.append(f"missing desktop entry: {launcher_path}")
    else:
        section = ""
        main_exec: str | None = None
        for raw_line in launcher_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line.startswith("[") and line.endswith("]"):
                section = line
                continue
            if re.search(r"/nix/store/[^\s/]*-hermes-desktop\b", line):
                failures.append(
                    f"hermes-launcher.desktop references Nix store hermes-desktop: {line}"
                )
            if line.startswith("Exec="):
                exec_val = line.split("=", 1)[1]
                if section == "[Desktop Entry]":
                    main_exec = exec_val
        if main_exec is None:
            failures.append("hermes-launcher.desktop missing [Desktop Entry] Exec= line")
        elif SOURCE_LAUNCH_SCRIPT not in main_exec:
            failures.append(
                f"hermes-launcher.desktop Exec does not run {SOURCE_LAUNCH_SCRIPT}: {main_exec}"
            )

    stale_desktop = root / "sw/share/applications/com.nousresearch.hermes.desktop"
    if stale_desktop.exists() or stale_desktop.is_symlink():
        failures.append(
            f"competing Nix hermes-desktop launcher present in closure: {stale_desktop}"
        )

    stale_bin = root / "sw/bin/hermes-desktop"
    if stale_bin.exists() or stale_bin.is_symlink():
        failures.append(
            f"stale Nix hermes-desktop binary present in closure: {stale_bin}"
        )

    icon_path = root / "sw/share/icons/hicolor/1024x1024/apps/hermes.png"
    if not icon_path.is_file():
        failures.append(f"missing Hermes icon in closure (needed by dev-launcher): {icon_path}")

    set_env = root / "etc/set-environment"
    if not set_env.is_file():
        failures.append(f"missing etc/set-environment: {set_env}")
    else:
        env_lines = parse_unit_lines(set_env)
        expected_export = f'export HERMES_HOME="{HERMES_HOME_DIR}"'
        if expected_export not in env_lines:
            failures.append(f"etc/set-environment missing {expected_export}")

    return failures


def check_nginx_proxy(root: Path) -> list[str]:
    failures: list[str] = []
    nginx_conf = resolve_nginx_conf(root)
    if nginx_conf is None or not nginx_conf.is_file():
        failures.append(f"could not locate generated nginx.conf from {root}")
        return failures

    config_text = nginx_conf.read_text(encoding="utf-8")
    go_hermes_blocks = [
        block
        for block in extract_nginx_server_blocks(config_text)
        if re.search(r"\bserver_name\s+go\b", block) and "location = /hermes" in block
    ]
    if not go_hermes_blocks:
        failures.append(f"nginx.conf missing `go` virtual host with `location = /hermes`: {nginx_conf}")
        return failures

    for block in go_hermes_blocks:
        if "proxy_pass http://127.0.0.1:9119;" not in block:
            failures.append(
                f"nginx `go` vhost does not proxy_pass to http://127.0.0.1:9119; ({nginx_conf})"
            )
        if "proxy_set_header Host 127.0.0.1:9119;" not in block:
            failures.append(
                f"nginx `go` vhost does not set Host header to 127.0.0.1:9119; ({nginx_conf})"
            )
        if "127.0.0.1:9120" in block:
            failures.append(
                f"nginx `go` vhost still references stale port 127.0.0.1:9120 ({nginx_conf})"
            )

    return failures


def check_units(root: Path, *, check_live_dropins: bool = False) -> list[str]:
    failures: list[str] = []
    etc_systemd_user = root / "etc/systemd/user"

    gw_path = etc_systemd_user / "hermes-gateway.service"
    dash_path = etc_systemd_user / "hermes-dashboard.service"
    missing_unit = False
    for path in (gw_path, dash_path):
        if not path.is_file():
            failures.append(f"missing unit file: {path}")
            missing_unit = True

    if not missing_unit:
        gw_lines = parse_unit_lines(gw_path)

        if "X-RestartIfChanged=false" not in gw_lines:
            failures.append("hermes-gateway.service missing X-RestartIfChanged=false")
        if any("HERMES_MANAGED=" in line for line in gw_lines):
            failures.append("hermes-gateway.service must not set HERMES_MANAGED (write-locks mutable ~/dev/hermes config)")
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
        if any("HERMES_MANAGED=" in line for line in dash_lines):
            failures.append("hermes-dashboard.service must not set HERMES_MANAGED (write-locks mutable ~/dev/hermes config)")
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

    failures.extend(check_launcher_and_closure(root))
    failures.extend(check_nginx_proxy(root))

    if check_live_dropins and HOST_USER_SYSTEMD.is_dir():
        for pattern in ("hermes-gateway*.service", "hermes-dashboard*.service"):
            for unit_file in sorted(HOST_USER_SYSTEMD.glob(pattern)):
                failures.append(
                    f"user unit shadows /etc/systemd/user/: {unit_file}"
                )
        for unit in ("hermes-gateway.service.d", "hermes-dashboard.service.d"):
            dropin_dir = HOST_USER_SYSTEMD / unit
            if dropin_dir.is_dir():
                for conf in sorted(dropin_dir.glob("*.conf")):
                    text = conf.read_text(encoding="utf-8")
                    if "RestartPreventExitStatus=75" in text or "RestartForceExitStatus=" in text:
                        failures.append(f"stale conflicting drop-in still active: {conf}")
                    if conf.name in ("20-openrouter.conf", "90-hermes-slim.conf"):
                        failures.append(f"obsolete redundant drop-in still active: {conf}")

    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "result",
        help="NixOS system closure root containing etc/ and sw/ (default: ./result)",
    )
    parser.add_argument(
        "--check-live-dropins",
        action="store_true",
        help="Also verify no ~/.config/systemd/user units or stale drop-ins shadow the NixOS units",
    )
    args = parser.parse_args()
    failures = check_units(args.root, check_live_dropins=args.check_live_dropins)
    if failures:
        for msg in failures:
            print(f"FAIL: {msg}", file=sys.stderr)
        return 1
    print(f"PASS: Hermes units, launcher, session env, and go/hermes nginx proxy verified under {args.root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
