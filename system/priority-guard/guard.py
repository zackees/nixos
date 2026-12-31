# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Keep calls and the desktop ahead of builds, whoever started them.

Every few seconds, as root:

- Zoom: every thread to nice -10. The session cannot raise priority itself
  (DefaultLimitNICE=0), and a Zoom launched from an agent's browser inherits
  nice 19. A correction to a Zoom outside an app-Zoom@ unit is logged as a
  WARNING: it means a launch path got past the wrapper. Inside the unit,
  some of Zoom's new threads still start at 0, so those are fixed quietly.
- Agents, ONLY during a Zoom meeting (see zoom_in_meeting): every process descended from an agent harness (clud, claude,
  codex) to nice 19. The harness used to start sessions at 19 itself, and
  this file relied on that; by 2026-11-19 every session ran at 0, so each
  compiler an agent spawned ran at normal priority until the next scan
  caught it, and short ones finished first. Zoom sat 17-20% of the time
  waiting for CPU. Renicing the whole tree means later children are born at
  19, and the rule below makes them SCHED_IDLE.
- Agent windows: each kitty-*.scope holding an agent gets cpu.idle=1, and
  back to 0 once no agent is left in it. SCHED_IDLE on a task does not make
  its cgroup idle: the kernel still hands a scope of SCHED_IDLE builds its
  full weight against Zoom's slice, so with ~25 agent scopes at weight 100
  Zoom waited for CPU as long as it ran. An idle cgroup is pre-empted by any
  non-idle one, which is what bosn.slice already relies on.
- Outside a meeting, agents are left alone (2026-11-29): demoted agent
  TUIs waited ~2.4x as long for a CPU as they ran, so typing in a claude
  window under a build got below one key a second. Build tools are still
  batch either way. When the meeting ends (60 s linger; and at guard start) the agent trees'
  non-build threads go back to nice 0 / SCHED_OTHER and the kitty scopes to
  cpu.idle=0; the demotion catches up within one scan when a meeting starts.
- Spectacle (screenshots): every thread to nice -10 as well, silently. A
  capture under a saturated box stalled or timed out at nice 0, and a user
  unit cannot lower its own nice (DefaultLimitNICE=0), so only root can make
  this stick. Its unit also carries CPUWeight=1000 (priority-guard.nix),
  which covers the first seconds before this loop reaches it.
- Batch work: SCHED_BATCH at nice 19 for the user's threads at nice >= 10
  (agents run at 19, build scopes at 10) and for known build tools at any
  nice. Plain nice was not enough: a runnable build still took a full slice
  on every CPU before a Zoom click was served, and with 150 runnable threads
  that was a call you could not click in (2026-11-02). SCHED_BATCH never
  preempts on wakeup, so a waking Zoom thread is served first, and nice 19 is
  the smallest share. It replaced SCHED_IDLE (2026-11-22): an idle-class
  thread can go many seconds without any CPU under load, and soldr 0.9.45's
  zccache stall watchdog read one 5 s sample without CPU progress as a hung
  compiler and SIGKILLed it (bosn CI, 8 kills on 2026-11-22). A batch thread
  always gets some CPU. Children inherit the policy at fork, so catching a
  make/cargo parent covers its whole tree; a thread a previous guard left
  in SCHED_IDLE is moved to SCHED_BATCH.
"""

import os
import pwd
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_qos  # noqa: E402

USER = "niteris"
NICE_ZOOM = -10
NICE_BUILD = 10  # threshold: the user's threads at this nice or above are batch
NICE_BATCH = 19
INTERVAL = 3.0
# Container builds. Declared CPUWeight=idle in configuration.nix, but a
# `systemctl set-property bosn.slice CPUWeight=10` (no --runtime) from any
# tool writes /etc/systemd/system.control, outranks the declared unit, and
# silently turned it back into a mere low weight once already.
IDLE_SLICES = ["/sys/fs/cgroup/bosn.slice/cpu.idle"]
# comm names (truncated to 15 chars by the kernel)
BUILD_TOOLS = {
    "cc", "cc1", "cc1plus", "cc1obj", "gcc", "g++", "c++", "clang", "clang++",
    "ld", "ld.lld", "ld.bfd", "ld.gold", "lld", "mold", "collect2", "as",
    "rustc", "cargo", "clippy-driver", "rustdoc", "build-script-b",
    "make", "gmake", "ninja", "cmake", "meson",
    "soldr", "soldr-daemon", "zccache", "zccache-daemon", "sccache",
    "buildkitd", "docker-buildx", "act", "bosn-daemon",
    "fbuild", "fbuild-daemon", "pytest",
    # Caught only via the agent tree until agents stopped being demoted
    # outside meetings (2026-11-29); comm is truncated to 15 chars.
    "cargo-clippy", "soldr-broker", "zccache-soldr", "dylint-driver-r",
    "nix", "nix-build", "nextest", "cargo-nextest", "uv-build",
}
# Real-time desktop / dictation / audio control-plane processes kept at
# nice -10 (non-RT threads only; RT threads like data-loop.0 are untouched,
# and threads already below -10 like PipeWire's -11 main loop stay untouched).
# Enforcing this from root applies immediately on switch without waiting for
# user@1000.service to reload LimitNICE at next login.
INTERACTIVE_BOOST = {
    ".voxtype-wrappe", "voxtype", "voxtype-osd-gtk", "voxtype-duckd",
    ".voxtype-popup-", "voxtype-popup",
    "pipewire", "wireplumber", "pipewire-pulse",
    "dbus-broker", "kwin_wayland",
}
# Agent harnesses: everything under one of these is batch work.
AGENTS = {"clud", "claude", "codex"}
NICE_AGENT = 19
CGROOT = "/sys/fs/cgroup"
# Only kitty window scopes are made idle. An agent under a service (Hermes's
# gateway) shares that cgroup with the service's own interactive work.
AGENT_SCOPE = "/app.slice/kitty-"


def comm(path: str) -> str:
    with open(f"{path}/comm") as f:  # io-ok: root daemon, not kitty
        return f.read().strip()


def boost_spectacle(uid: int) -> None:
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        base = f"/proc/{pid}"
        try:
            if comm(base) != ".spectacle-wrap" or os.stat(base).st_uid != uid:
                continue
            for t in os.listdir(f"{base}/task"):
                tid = int(t)
                if os.sched_getscheduler(tid) == os.SCHED_IDLE:
                    os.sched_setscheduler(tid, os.SCHED_OTHER, os.sched_param(0))
                if os.getpriority(os.PRIO_PROCESS, tid) > NICE_ZOOM:
                    os.setpriority(os.PRIO_PROCESS, tid, NICE_ZOOM)
        except OSError:
            continue


def scan(uid: int) -> dict[int, tuple[int, str, bool]]:
    """pid -> (ppid, comm, owned by uid), for every live process."""
    procs = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        base = f"/proc/{pid}"
        try:
            with open(f"{base}/stat") as f:  # io-ok: root daemon, not kitty
                stat = f.read()
            mine = os.stat(base).st_uid == uid
        except OSError:
            continue
        # comm sits in parentheses and may itself contain ") ".
        name = stat[stat.index("(") + 1:stat.rindex(")")]
        ppid = int(stat[stat.rindex(")") + 2:].split()[1])
        procs[int(pid)] = (ppid, name, mine)
    return procs


def agent_tree(procs: dict[int, tuple[int, str, bool]]) -> set[int]:
    """The user's processes that are, or descend from, an agent harness."""
    memo: dict[int, bool] = {}

    def under(pid: int) -> bool:
        chain = []
        while pid > 1 and pid in procs and pid not in memo:
            ppid, name, mine = procs[pid]
            if mine and name in AGENTS:
                memo[pid] = True
                break
            chain.append(pid)
            pid = ppid
        hit = memo.get(pid, False)
        for c in chain:
            memo[c] = hit
        return hit

    return {pid for pid, (_, _, mine) in procs.items() if mine and under(pid)}


def cgroup_of(pid: int) -> str | None:
    try:
        with open(f"/proc/{pid}/cgroup") as f:  # io-ok: root daemon, not kitty
            return f.read().strip().split("::", 1)[1]
    except (OSError, IndexError):
        return None


def idle_agent_scopes(procs: dict[int, tuple[int, str, bool]], uid: int,
                      demote: bool) -> None:
    """cpu.idle=1 on kitty scopes with an agent in them (while demoting), 0 on the rest."""
    want = set()
    for pid, (_, name, mine) in procs.items():
        if demote and mine and name in AGENTS:
            cg = cgroup_of(pid)
            if cg and AGENT_SCOPE in cg and cg.endswith(".scope"):
                want.add(cg)
    app = f"{CGROOT}/user.slice/user-{uid}.slice/user@{uid}.service/app.slice"
    try:
        scopes = [e for e in os.listdir(app) if e.startswith("kitty-") and e.endswith(".scope")]
    except OSError:
        return
    for e in scopes:
        rel = f"{app}/{e}"[len(CGROOT):]
        path = f"{app}/{e}/cpu.idle"
        target = "1" if rel in want else "0"
        try:
            with open(path) as f:  # io-ok: root daemon, not kitty
                if f.read().strip() == target:
                    continue
            with open(path, "w") as f:  # io-ok: root daemon, not kitty
                f.write(target)
        except OSError:
            continue  # scope went away


MEETING_PORTS = {8801, 8802}  # Zoom's media ports, used over TCP when UDP is blocked
MEETING_LINGER = 60.0  # s; media sockets churn, so do not flap mid-call


def zoom_in_meeting(uid: int, procs: dict[int, tuple[int, str, bool]],
                    proc: str = "/proc") -> bool:
    """A Zoom process holds a media socket: any UDP, or TCP to 8801/8802.

    Not mere presence: Zoom sits in the tray for days (2026-11-29: up 2 days,
    no meeting), and demoting agents for all of that is what this replaced.
    An idle client holds no UDP socket at all.

    /proc/<pid>/net shows only that process's network namespace, and Zoom's
    webview renderers sit in an empty one, so read every namespace in use.
    Reading just the last process's hid live calls (2026-12-31, #108).
    """
    inodes: set[str] = set()
    netns_pids: dict[str, int] = {}  # one process to read each namespace through
    for pid, (_, _, mine) in procs.items():
        if not mine:
            continue
        try:
            if not os.readlink(f"{proc}/{pid}/exe").startswith("/opt/zoom/"):
                continue
            netns_pids.setdefault(os.readlink(f"{proc}/{pid}/ns/net"), pid)
            fds = os.listdir(f"{proc}/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                t = os.readlink(f"{proc}/{pid}/fd/{fd}")
            except OSError:
                continue  # closed mid-scan
            if t.startswith("socket:["):
                inodes.add(t[8:-1])
    return bool(inodes) and any(
        media_socket_open(inodes, f"{proc}/{pid}/net") for pid in netns_pids.values())


def media_socket_open(inodes: set[str], net_dir: str) -> bool:
    """One of these sockets is a meeting's, per one namespace's socket tables."""
    for table in ("udp", "udp6", "tcp", "tcp6"):
        try:
            with open(f"{net_dir}/{table}") as f:  # io-ok: root daemon, not kitty
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            if len(cols) < 10 or cols[9] not in inodes:
                continue
            if table.startswith("udp") or int(cols[2].rsplit(":", 1)[1], 16) in MEETING_PORTS:
                return True
    return False


def main() -> None:
    uid = pwd.getpwnam(USER).pw_uid
    qos_mgr = net_qos.ZoomNetQosManager(uid)
    stop = False

    def _on_stop(_signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)

    was_demoting: bool | None = None  # None: first scan, restore unconditionally
    last_meeting = float("-inf")
    try:
        while not stop:
            zoom_fixed = 0
            procs = scan(uid)
            if zoom_in_meeting(uid, procs):
                last_meeting = time.monotonic()
            demote = time.monotonic() - last_meeting < MEETING_LINGER
            restore = not demote and was_demoting is not False
            if demote != was_demoting:
                print(f"Zoom meeting {'active: demoting' if demote else 'not active: not demoting'} agents",
                      flush=True)
            was_demoting = demote
            qos_mgr.tick(demote)
            agents = agent_tree(procs)
            idle_agent_scopes(procs, uid, demote)
            for pid, (_, name, mine) in procs.items():
                base = f"/proc/{pid}"
                # By the process's name, not each thread's: a daemon's workers
                # are called tokio-rt-worker and the like.
                tool = name in BUILD_TOOLS
                if not (mine or tool):
                    continue  # build tools are batch whoever runs them
                try:
                    exe = os.readlink(f"{base}/exe")
                    tids = os.listdir(f"{base}/task")
                    with open(f"{base}/cgroup") as f:  # io-ok: root daemon, not kitty
                        cgroup = f.read()
                except OSError:
                    continue
                is_zoom = mine and exe.startswith("/opt/zoom/")
                is_snap = mine and "-spectacle-" in exe
                is_boost = mine and (name in INTERACTIVE_BOOST or "-voxtype-popup-" in exe)
                is_agent = pid in agents and not (is_zoom or is_snap or is_boost)
                if restore and is_agent and not tool:
                    for t in tids:
                        try:
                            tid = int(t)
                            if os.sched_getscheduler(tid) in (os.SCHED_BATCH, os.SCHED_IDLE):
                                os.sched_setscheduler(tid, os.SCHED_OTHER, os.sched_param(0))
                            if os.getpriority(os.PRIO_PROCESS, tid) > 0:
                                os.setpriority(os.PRIO_PROCESS, tid, 0)
                        except OSError:
                            continue
                    continue
                if is_agent and not demote:
                    if tool:
                        is_agent = False  # still batch, via the tool rule
                    else:
                        continue  # leave the agent's own processes alone
                for t in tids:
                    tid = int(t)
                    try:
                        ni = os.getpriority(os.PRIO_PROCESS, tid)
                        if is_zoom:
                            if ni > NICE_ZOOM:
                                os.setpriority(os.PRIO_PROCESS, tid, NICE_ZOOM)
                                if "/app-Zoom@" not in cgroup:
                                    zoom_fixed += 1
                            continue
                        if is_snap or is_boost:
                            policy = os.sched_getscheduler(tid)
                            if policy in (os.SCHED_IDLE, os.SCHED_BATCH):
                                os.sched_setscheduler(tid, os.SCHED_OTHER, os.sched_param(0))
                            if policy in (os.SCHED_OTHER, os.SCHED_IDLE, os.SCHED_BATCH) and ni > NICE_ZOOM:
                                os.setpriority(os.PRIO_PROCESS, tid, NICE_ZOOM)
                            continue
                        if is_agent and ni < NICE_AGENT:
                            os.setpriority(os.PRIO_PROCESS, tid, NICE_AGENT)
                            ni = NICE_AGENT
                        policy = os.sched_getscheduler(tid)
                        if policy not in (os.SCHED_OTHER, os.SCHED_IDLE, os.SCHED_BATCH):
                            continue  # real-time audio
                        if tool or (mine and ni >= NICE_BUILD) or policy != os.SCHED_OTHER:
                            if ni < NICE_BATCH:
                                os.setpriority(os.PRIO_PROCESS, tid, NICE_BATCH)
                            if policy != os.SCHED_BATCH:
                                os.sched_setscheduler(tid, os.SCHED_BATCH, os.sched_param(0))
                    except OSError:
                        continue  # thread exited mid-scan
            for path in IDLE_SLICES:
                try:
                    with open(path) as f:  # io-ok: root daemon, not kitty
                        if f.read().strip() == "1":
                            continue
                    with open(path, "w") as f:  # io-ok: root daemon, not kitty
                        f.write("1")
                    print(f"WARNING: {path} was not idle; something overrode "
                          "CPUWeight=idle (check /etc/systemd/system.control)",
                          file=sys.stderr, flush=True)
                except OSError:
                    pass  # slice not created yet
            if zoom_fixed:
                print(f"WARNING: reniced {zoom_fixed} Zoom threads to {NICE_ZOOM} "
                      "outside app-Zoom@; a launch path bypassed the wrapper",
                      file=sys.stderr, flush=True)
            # Between full scans, re-check only for Spectacle every 0.5 s: a
            # capture lasts a few seconds, so a 3 s wait for nice -10 is most of it.
            for _ in range(int(INTERVAL / 0.5)):
                if stop:
                    break
                time.sleep(0.5)
                boost_spectacle(uid)
    finally:
        qos_mgr.tick(False)


if __name__ == "__main__":
    main()
