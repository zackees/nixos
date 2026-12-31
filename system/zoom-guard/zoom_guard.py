# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""zoom-guard: pick Zoom's settings profile, and step down when it breaks.

Every forced Zoom setting here once fixed something and could itself break
Zoom; since the wrapper re-applies it at every start, a bad one would wedge
Zoom in a crash -> relaunch -> same setting loop. This keeps a ladder of
profiles, records hard failures, and steps down a rung (pinned 24 h, then one
probe back up) when the current rung keeps failing.

Hard failures only: an early exit, a crash, a unit restart, or llvmpipe
software rendering under a GPU profile. A clean quit never counts, so quitting
and relaunching quickly cannot demote. A black camera view cannot be told
apart from a camera that is switched off, so that case is manual:
`zoom-guard step-down`.

Never kills Zoom, never edits zoomus.conf while Zoom runs, and fails open:
the wrapper uses the rank-0 profile if this script errors or times out.

  pre                  -> profile lines for the wrapper (ENV k v / CONF k v)
  watch UNIT           -> observe one Zoom run, record the outcome (never kills)
  check-live PID       -> read-only: exit 0 if healthy/in-meeting, 1 if wedged
  recover [PID [WHY]]  -> gracefully stop (SIGTERM, then SIGKILL) a wedged Zoom
  status | step-down | reset
"""

import fcntl
import glob
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time

STATE_DIR = os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "zoom-guard")
STATE = os.path.join(STATE_DIR, "state.json")
DISABLE = os.path.expanduser("~/.config/zoom-guard/disable")

EGL = ("__EGL_EXTERNAL_PLATFORM_CONFIG_DIRS",
       "/run/opengl-driver/share/egl/egl_external_platform.d")
OCL = ("OCL_ICD_VENDORS", "/run/opengl-driver/etc/OpenCL/vendors")
PROFILES = [
    {   # rank 0: GPU rendering via XWayland (native Wayland drew the camera
        # black on NVIDIA), GPU OpenCL effects, and KWin native titlebars
        # (showSystemTitlebar=false uses QML DragHandler -> startSystemMove()
        # over XWayland, which loses ButtonRelease/EnterNotify on fast/mixed-DPI
        # drags and leaves Zoom stuck; see zackees/nixos#88).
        "name": "gpu-xwayland", "gpu": True,
        "env": [EGL, OCL],
        "conf": {"xwayland": "true", "showSystemTitlebar": "true",
                 "enablegpucomputeutilization": "true",
                 "enablehardwareaccforvideosend": "true",
                 "enablehardwareaccforvideoreceive": "true"},
    },
    {   # rank 1 (floor): everything on the CPU, the configuration Zoom ran
        # in for months before the GPU work.
        "name": "safe-software", "gpu": False,
        "env": [("LIBGL_ALWAYS_SOFTWARE", "1")],
        "conf": {"xwayland": "true", "showSystemTitlebar": "true",
                 "enablegpucomputeutilization": "false",
                 "enablehardwareaccforvideosend": "false",
                 "enablehardwareaccforvideoreceive": "false"},
    },
]
FLOOR = len(PROFILES) - 1
PIN_S = 24 * 3600
WINDOW_S = 10 * 60      # two failures at one rank within this demote
PRUNE_S = 30 * 60
EARLY_S = 60            # an exit sooner than this is a failure
GOOD_S = 120            # alive this long with no failure is a good run
FATAL_SIGNALS = {"SEGV", "ABRT", "BUS", "ILL", "FPE", "11", "6", "7", "4", "8"}
USER_QUIT_SIGNALS = {"TERM", "HUP", "INT", "KILL", "15", "1", "2", "9"}
SYS_POLL = 7
SYS_FUTEX = 202
SYS_RESTART_SYSCALL = 219
PA_RESTART_MARGIN_US = 5_000_000
MEETING_PORTS = {8801, 8802}  # Zoom's media ports, used over TCP when UDP is blocked


# ── pure logic ──────────────────────────────────────────────────────────

def empty() -> dict:
    return {"v": 1, "rank": 0, "pinned_until": 0, "good_at": None, "failures": []}


def valid(state) -> dict:
    if not isinstance(state, dict) or state.get("v") != 1:
        return empty()
    base = empty()
    base.update({k: state[k] for k in base if k in state})
    if not isinstance(base["rank"], int) or not 0 <= base["rank"] <= FLOOR:
        base["rank"] = 0
    return base


def decide(state: dict, now: float) -> tuple[int, bool]:
    """Rank to start with, and whether this start is a probe back up."""
    if state["rank"] > 0 and now >= state["pinned_until"]:
        return 0, True
    return state["rank"], False


def classify(props: dict, lived_s: float) -> str | None:
    """Failure reason for a finished Zoom unit, or None for a clean run."""
    if int(props.get("NRestarts") or 0) > 0:
        return "restart"
    result = props.get("Result", "success")
    code = str(props.get("ExecMainCode", ""))      # exited(1) | killed(2) | dumped(3)
    status = str(props.get("ExecMainStatus", "0"))
    is_killed = code in {"killed", "2"}
    is_dumped = code in {"dumped", "3"}
    if result == "core-dump" or is_dumped:
        return "crash"
    if is_killed and status in FATAL_SIGNALS:
        return "crash"
    if result == "success" or (is_killed and status in USER_QUIT_SIGNALS):
        return None                            # the user quit or recovery killed it
    return "early-exit" if lived_s < EARLY_S else None


def parse_syscall(text: str) -> tuple[int, list[int]] | None:
    """Parse /proc/<tid>/syscall -> (syscall_nr, args), or None if running."""
    parts = text.strip().split()
    if not parts or parts[0] == "running":
        return None
    try:
        nr = int(parts[0], 0)
        args = [int(tok, 0) for tok in parts[1:]]
    except ValueError:
        return None
    return nr, args


def parse_ctxt_switches(status_text: str) -> int | None:
    """Sum voluntary + nonvoluntary context switches from /proc/<tid>/status."""
    total = 0
    found = 0
    for line in status_text.splitlines():
        if line.startswith(("voluntary_ctxt_switches:", "nonvoluntary_ctxt_switches:")):
            try:
                total += int(line.split(":", 1)[1].strip())
                found += 1
            except ValueError:
                return None
    return total if found else None


def parse_proc_start_us(stat_text: str, clk_tck: int) -> int | None:
    """Extract process start time (field 22 of /proc/<pid>/stat) in monotonic us."""
    if clk_tck <= 0:
        return None
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None
    rest = stat_text[rparen + 1:].split()
    # Field 3 is rest[0], so field 22 (starttime) is rest[19].
    if len(rest) <= 19:
        return None
    try:
        ticks = int(rest[19])
    except ValueError:
        return None
    return ticks * 1_000_000 // clk_tck


def is_mutex_futex_wait(parsed: tuple[int, list[int]] | None) -> int | None:
    """Return mutex address if blocked in unbounded FUTEX_WAIT (__lll_lock_wait)."""
    if parsed is None:
        return None
    nr, args = parsed
    if nr != SYS_FUTEX or len(args) < 4:
        return None
    op = args[1] & 0x7f
    timeout_ptr = args[3]
    if op == 0 and timeout_ptr == 0:
        return args[0]
    return None


def is_disconnected_pulse_poll(parsed: tuple[int, list[int]] | None) -> bool:
    """True when libpulse's threaded-ml thread only polls its wakeup pipe (nfds=1)."""
    if parsed is None:
        return False
    nr, args = parsed
    return nr in (SYS_POLL, SYS_RESTART_SYSCALL) and len(args) >= 2 and args[1] == 1


def has_meeting_socket(inodes: set[str], net_tables: dict[str, str]) -> bool:
    """True if any owned socket inode is UDP or TCP to Zoom media ports 8801/8802."""
    if not inodes:
        return False
    for table, text in net_tables.items():
        for row in text.splitlines()[1:]:
            cols = row.split()
            if len(cols) < 10 or cols[9] not in inodes:
                continue
            if table.startswith("udp"):
                return True
            try:
                if int(cols[2].rsplit(":", 1)[1], 16) in MEETING_PORTS:
                    return True
            except ValueError:
                continue
    return False


def diagnose_live_zoom(
    main_samples: list[tuple[int | None, int | None]],
    *,
    zoom_start_us: int | None = None,
    pw_pulse_start_us: int | None = None,
    threaded_ml_syscalls: list[tuple[int, list[int]] | None] = (),
    in_meeting: bool = False,
) -> str | None:
    """Classify an idle live Zoom process as deadlocked, PA-orphaned, or healthy.

    Never flags a Zoom that is in an active meeting, and requires PulseAudio
    corroboration (pipewire-pulse restarted after Zoom, or threaded-ml lost its
    PulseAudio socket) before diagnosing main-thread-deadlock so transient CPU
    or I/O stalls under heavy build load cannot false-trigger.
    """
    if in_meeting:
        return None
    pa_restarted = (
        zoom_start_us is not None
        and pw_pulse_start_us is not None
        and pw_pulse_start_us > zoom_start_us + PA_RESTART_MARGIN_US
    )
    pa_disconnected = (
        len(threaded_ml_syscalls) > 0
        and all(is_disconnected_pulse_poll(s) for s in threaded_ml_syscalls)
    )
    if len(main_samples) >= 2 and (pa_restarted or pa_disconnected):
        addrs = [addr for addr, _ in main_samples]
        ctxts = [ctxt for _, ctxt in main_samples]
        if (
            addrs[0] is not None
            and ctxts[0] is not None
            and all(a == addrs[0] for a in addrs)
            and all(c == ctxts[0] for c in ctxts)
        ):
            return "main-thread-deadlock"
    if pa_restarted and pa_disconnected:
        return "pulseaudio-orphaned"
    return None


def record(state: dict, rank: int, why: str | None, now: float,
           lived_s: float = GOOD_S) -> tuple[dict, str]:
    """Fold one run's outcome into the state; returns (state, action)."""
    s = valid(json.loads(json.dumps(state)))
    s["failures"] = [f for f in s["failures"] if now - f["t"] < PRUNE_S]
    if why is None:
        if lived_s >= GOOD_S:
            s["good_at"] = now
            s["failures"] = [f for f in s["failures"] if f["rank"] != rank]
            if rank < s["rank"]:               # a probe back up worked
                s["rank"], s["pinned_until"] = rank, 0
                return s, "promoted"
        return s, "ok"
    s["failures"].append({"t": now, "rank": rank, "why": why})
    recent = [f for f in s["failures"] if f["rank"] == rank and now - f["t"] < WINDOW_S]
    if why == "llvmpipe" or len(recent) >= 2:
        if rank >= FLOOR:
            return s, "floor"
        s["rank"], s["pinned_until"] = rank + 1, now + PIN_S
        return s, "demoted"
    return s, "counted"


def step_down(state: dict, now: float) -> tuple[dict, str]:
    s = valid(state)
    if s["rank"] >= FLOOR:
        return s, "floor"
    s["rank"], s["pinned_until"] = s["rank"] + 1, now + PIN_S
    return s, "demoted"


# ── I/O shell ───────────────────────────────────────────────────────────

def load() -> dict:
    try:
        with open(STATE) as f:
            return valid(json.load(f))
    except (OSError, ValueError):
        return empty()


def save(state: dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(STATE + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE)


def say(msg: str, urgent: bool = False) -> None:
    print(f"zoom-guard: {msg}", file=sys.stderr, flush=True)
    try:
        subprocess.run(["notify-send", "-a", "Zoom guard", "-u",
                        "critical" if urgent else "normal", "Zoom", msg],
                       timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def unit_props(unit: str) -> dict:
    out = subprocess.run(
        ["systemctl", "--user", "show", unit, "-p",
         "ActiveState,Result,ExecMainCode,ExecMainStatus,NRestarts,MainPID,ControlGroup"],
        capture_output=True, text=True, timeout=10).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def read_text(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def find_zoom_pid_in_unit(unit: str, props: dict | None = None) -> int | None:
    """Find the real `/opt/zoom/zoom` PID inside an app-Zoom@*.service cgroup."""
    p = props if props is not None else unit_props(unit)
    cg = p.get("ControlGroup", "")
    if cg:
        procs = read_text(f"/sys/fs/cgroup{cg}/cgroup.procs") or ""
        for line in procs.splitlines():
            line = line.strip()
            if not line.isdigit():
                continue
            comm = (read_text(f"/proc/{line}/comm") or "").strip()
            if comm == "zoom":
                return int(line)
    main_pid = p.get("MainPID", "0")
    return int(main_pid) if main_pid.isdigit() and int(main_pid) > 0 else None


def zoom_unit_for_pid(pid: int) -> str | None:
    text = read_text(f"/proc/{pid}/cgroup") or ""
    m = re.search(r"(app-Zoom@[^/\s]+\.service)", text)
    return m.group(1) if m else None


def sample_main_thread(pid: int) -> tuple[int | None, int | None] | None:
    sc_text = read_text(f"/proc/{pid}/syscall")
    st_text = read_text(f"/proc/{pid}/status")
    if sc_text is None or st_text is None:
        return None
    return is_mutex_futex_wait(parse_syscall(sc_text)), parse_ctxt_switches(st_text)


def read_threaded_ml_syscalls(pid: int) -> list[tuple[int, list[int]] | None]:
    out = []
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return out
    for tid in tids:
        comm = (read_text(f"/proc/{pid}/task/{tid}/comm") or "").strip()
        if comm == "threaded-ml":
            sc = read_text(f"/proc/{pid}/task/{tid}/syscall")
            if sc is not None:
                out.append(parse_syscall(sc))
    return out


def pipewire_pulse_start_us() -> int | None:
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", "pipewire-pulse.service", "-p",
             "ActiveState,ActiveEnterTimestampMonotonic"],
            capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if props.get("ActiveState") != "active":
        return None
    raw = props.get("ActiveEnterTimestampMonotonic", "")
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def zoom_cgroup_pids(pid: int) -> list[int]:
    """All `/opt/zoom/*` PIDs sharing `pid`'s cgroup (or `[pid]` as fallback)."""
    pids: list[int] = []
    cg_text = read_text(f"/proc/{pid}/cgroup") or ""
    if "::" in cg_text:
        cg = cg_text.strip().split("::", 1)[1]
        procs = read_text(f"/sys/fs/cgroup{cg}/cgroup.procs") or ""
        for line in procs.splitlines():
            line = line.strip()
            if not line.isdigit():
                continue
            p = int(line)
            try:
                if os.readlink(f"/proc/{p}/exe").startswith("/opt/zoom/"):
                    pids.append(p)
            except OSError:
                continue
    return pids or [pid]


def is_zoom_in_meeting(pid: int) -> bool:
    """True if any Zoom process in the unit holds `/dev/video*` or a media socket.

    Scans every `/opt/zoom/*` process in the cgroup (matching priority-guard's
    zoom_in_meeting heuristic) and fails safe: if `/proc/<pid>/fd` cannot be
    inspected, assumes a meeting may be in progress. Reads the socket tables
    of every network namespace in use: webview renderers sit in an empty one,
    and reading only the last process's hid live calls (#108).
    """
    inodes: set[str] = set()
    netns_pids: dict[str, int] = {}
    for p in zoom_cgroup_pids(pid):
        try:
            fds = os.listdir(f"/proc/{p}/fd")
            netns_pids.setdefault(os.readlink(f"/proc/{p}/ns/net"), p)
        except OSError:
            if p == pid:
                return True
            continue
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{p}/fd/{fd}")
            except OSError:
                continue
            if target.startswith("/dev/video"):
                return True
            if target.startswith("socket:["):
                inodes.add(target[8:-1])
    return any(
        has_meeting_socket(inodes, {
            table: read_text(f"/proc/{p}/net/{table}") or ""
            for table in ("udp", "udp6", "tcp", "tcp6")
        })
        for p in netns_pids.values()
    )


def check_live_pid(
    pid: int,
    *,
    include_pulse_check: bool = True,
    samples: int = 11,
    interval_s: float = 0.5,
) -> str | None:
    """Read-only check: return failure reason if an idle Zoom PID is wedged, else None."""
    if is_zoom_in_meeting(pid):
        return None
    s0 = sample_main_thread(pid)
    if s0 is None:
        return None
    stat_text = read_text(f"/proc/{pid}/stat") or ""
    zoom_start = parse_proc_start_us(stat_text, os.sysconf("SC_CLK_TCK"))
    ml = read_threaded_ml_syscalls(pid)
    pw_start = pipewire_pulse_start_us()
    pa_corroborated = (
        (zoom_start is not None and pw_start is not None and pw_start > zoom_start + PA_RESTART_MARGIN_US)
        or (bool(ml) and all(is_disconnected_pulse_poll(s) for s in ml))
    )
    if s0[0] is not None and pa_corroborated:
        taken = [s0]
        for _ in range(max(1, samples - 1)):
            time.sleep(interval_s)
            sn = sample_main_thread(pid)
            if sn is None:
                return None
            taken.append(sn)
            if sn[0] != s0[0] or sn[1] != s0[1]:
                break
        why = diagnose_live_zoom(
            taken,
            zoom_start_us=zoom_start,
            pw_pulse_start_us=pw_start,
            threaded_ml_syscalls=ml,
            in_meeting=is_zoom_in_meeting(pid),
        )
        if why:
            return why
    if include_pulse_check:
        return diagnose_live_zoom(
            [s0],
            zoom_start_us=zoom_start,
            pw_pulse_start_us=pw_start,
            threaded_ml_syscalls=ml,
            in_meeting=is_zoom_in_meeting(pid),
        )
    return None


def recover_zoom(pid: int, unit: str | None = None, reason: str = "") -> None:
    """Gracefully stop (SIGTERM -> 2 s grace -> SIGKILL) a confirmed wedged Zoom."""
    unit = unit or zoom_unit_for_pid(pid)
    if unit:
        subprocess.run(["systemctl", "--user", "kill", "-s", "SIGTERM", unit],
                       check=False, timeout=5)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    grace = time.time() + 2.0
    while os.path.exists(f"/proc/{pid}") and time.time() < grace:
        time.sleep(0.05)
    if os.path.exists(f"/proc/{pid}"):
        if unit:
            subprocess.run(["systemctl", "--user", "kill", "-s", "SIGKILL", unit],
                           check=False, timeout=5)
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    if unit:
        subprocess.run(["systemctl", "--user", "stop", unit],
                       check=False, timeout=10)
        subprocess.run(["systemctl", "--user", "reset-failed", unit],
                       check=False, timeout=5)
    deadline = time.time() + 2.0
    while os.path.exists(f"/proc/{pid}") and time.time() < deadline:
        time.sleep(0.05)
    if not os.path.exists(f"/proc/{pid}"):
        cfg_dir = os.path.join(
            os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
            "zoom",
        )
        for sock in glob.glob(os.path.join(cfg_dir, "qtsingleapp-zoom-*")):
            try:
                if stat.S_ISSOCK(os.lstat(sock).st_mode):
                    os.unlink(sock)
            except OSError:
                pass
    if reason == "pulseaudio-orphaned":
        say("Zoom audio disconnected after PipeWire restart — restarting cleanly")
    elif reason == "main-thread-deadlock":
        say("Zoom froze (main-thread deadlock) — restarting cleanly")
    else:
        say(f"Restarted unresponsive Zoom ({reason or 'manual'})")


def uses_llvmpipe(pid: int | str) -> bool:
    try:
        for t in os.listdir(f"/proc/{pid}/task"):
            with open(f"/proc/{pid}/task/{t}/comm") as f:
                if f.read().startswith("llvmpipe"):
                    return True
    except OSError:
        pass
    return False


def cmd_pre() -> None:
    if os.path.exists(DISABLE) or os.environ.get("ZOOM_GUARD") == "off":
        print("PROFILE none")
        return
    state = load()
    rank, probe = decide(state, time.time())
    p = PROFILES[rank]
    print(f"PROFILE {p['name']} {rank}")
    for k, v in p["env"]:
        print(f"ENV {k} {v}")
    for k, v in p["conf"].items():
        print(f"CONF {k} {v}")
    if probe:
        say(f"retrying {p['name']} after a 24 h fallback. If it misbehaves "
            "(black video, crashes), run: zoom-guard step-down")
    elif rank > 0:
        say(f"started with fallback profile {p['name']}; "
            "`zoom-guard reset` returns to the GPU profile")


def cmd_watch(unit: str, rank: int) -> None:
    started = time.time()
    why = None
    for at in (20, 60, GOOD_S):
        time.sleep(max(0, started + at - time.time()))
        props = unit_props(unit)
        if props.get("ActiveState") != "active":
            break
        zpid = find_zoom_pid_in_unit(unit, props)
        if PROFILES[rank]["gpu"] and at >= 60 and zpid and uses_llvmpipe(zpid):
            why = "llvmpipe"
            break
    while why is None and unit_props(unit).get("ActiveState") == "active":
        time.sleep(15)
    lived = time.time() - started
    if why is None:
        why = classify(unit_props(unit), lived)
    state, action = record(load(), rank, why, time.time(), lived)
    save(state)
    name = PROFILES[rank]["name"]
    print(f"zoom-guard: {unit} rank={rank} lived={lived:.0f}s why={why} -> {action}",
          file=sys.stderr, flush=True)
    if action == "demoted":
        say(f"{name} failed ({why}); next Zoom start uses "
            f"{PROFILES[state['rank']]['name']} for 24 h", urgent=True)
    elif action == "floor":
        say(f"Zoom is failing even with {name} ({why}); "
            "the guard has no lower profile. See journalctl --user -t zoom-guard",
            urgent=True)
    elif action == "promoted":
        say(f"{name} works again; it is the default once more")


def cmd_check_live(argv: list[str]) -> int:
    if len(argv) != 1 or not argv[0].isdigit():
        print("usage: zoom-guard check-live PID", file=sys.stderr)
        return 2
    why = check_live_pid(int(argv[0]))
    if why is None:
        return 0
    print(why)
    return 1


def cmd_recover(argv: list[str]) -> int:
    if argv and argv[0].isdigit():
        pid = int(argv[0])
        reason = argv[1] if len(argv) > 1 else "manual"
    else:
        out = subprocess.run(
            ["pgrep", "-o", "-u", str(os.getuid()), "-x", "zoom"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
        if not out.isdigit():
            print("zoom is not running", file=sys.stderr)
            return 1
        pid = int(out)
        reason = argv[0] if argv else "manual"
    recover_zoom(pid, reason=reason)
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "pre":
        cmd_pre()
    elif cmd == "watch":
        cmd_watch(argv[2], int(argv[3]))
    elif cmd == "check-live":
        return cmd_check_live(argv[2:])
    elif cmd == "recover":
        return cmd_recover(argv[2:])
    elif cmd == "step-down":
        state, action = step_down(load(), time.time())
        save(state)
        print(f"{action}: next Zoom start uses {PROFILES[state['rank']]['name']} "
              "(restart Zoom when you can)")
    elif cmd == "reset":
        save(empty())
        print(f"reset: next Zoom start uses {PROFILES[0]['name']}")
    elif cmd == "status":
        s = load()
        print(json.dumps({"profile": PROFILES[s["rank"]]["name"], **s}, indent=1))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
