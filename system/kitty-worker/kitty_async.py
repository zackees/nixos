"""kitty's half of kitty-worker: ask, never wait.

Runs on kitty's main thread, which draws every terminal, so it must not
block: no file or /proc access after install, only running-process's
non-blocking service client (running_process_service) and in-memory reads
of the last reply. Its send() refuses at once when the worker is down or
behind, and replies are collected by polling try_recv() from a timer. A
dead or slow worker costs stale labels, never a frozen terminal.

    client = get()            # the one Client, kept on kitty's boss
    with client.offline():    # kitty's /proc lookups answered from the cache
        exe = window.get_exe_of_child()
    client.branch(wd)         # '' until the worker has answered
    client.remote(wd)         # origin's https URL, '' likewise
    client.write(path, text)  # atomic write, done by the worker
    client.read(path)         # ask; client.files[path] holds the answer later
    client.request(msg, f)    # f(reply) runs on kitty's thread when it arrives
    client.listeners.append(f)  # called after each reply

Loaded by tab_bar.py, including on SIGUSR1; install() replaces the timers
and keeps the connection, which lives on the boss with the cached state.
The service client's own thread finds the worker, health-probes it, and if
it is gone asks systemd to start it -- none of that on kitty's thread.
"""

import json
import os
import sys
from contextlib import contextmanager

# The running-process wheel packaged by system/kitty-worker.nix, pinned to the
# release worker.py names. Importing it loads the native extension only.
_SITE = "/run/current-system/sw/share/kitty-worker/site"
if _SITE not in sys.path:
    sys.path.insert(0, _SITE)
# io-ok: one import at module load (kitty start / SIGUSR1), not on a timer or draw
import running_process_service as rps

PANES_INTERVAL = 0.5
POLL_INTERVAL = 0.05
MAX_REPLIES_PER_TICK = 256

SPEC = rps.ServiceSpec(
    name="kitty-worker",
    version="2",
    payload_protocol=0xF0B7,  # private use: one machine, not registered
    # systemd supervises the worker; a client that finds it gone asks systemd
    # rather than starting a second, unsupervised copy.
    command=["/run/current-system/sw/bin/systemctl", "--user", "start", "kitty-worker.service"],
    # A dead worker closes the socket, which the client sees at once; the probe
    # only catches one that hangs. And it is not cheap: running-process before
    # 794f1fbd maps the worker's 31 MB python into kitty and hashes it on a
    # rayon pool of one thread per CPU. At 2 s that was 128 threads and 64% of
    # a core inside kitty, at kitty's raised priority (2027-01-01).
    health_interval=60.0,
    spawn_budget=(3, 30.0),
)

_RAYON = "RAYON_NUM_THREADS"


def connect():
    """A new service connection whose hashing stays on one thread.

    rayon sizes its pool once per process, at the first probe, from this
    variable. _release_rayon() drops it again at the first reply, so shells
    kitty starts do not inherit it and build single-threaded.
    """
    if _RAYON not in os.environ:
        os.environ[_RAYON] = "1"
        connect.capped = True
    return rps.ServiceClient.connect(SPEC, queue_depth=256)


connect.capped = False


def _release_rayon():
    if connect.capped:
        connect.capped = False
        os.environ.pop(_RAYON, None)


class Client:
    def __init__(self, boss, service=None):
        self.boss = boss
        self.procs = {}       # pid -> {cmdline, cwd, exe, resurrect_token?}, from the last reply
        self.groups = {}      # pgid -> [pids in pgid], from the last reply
        self.branches = {}    # dir -> branch
        self.remotes = {}     # dir -> origin's https URL
        self.files = {}       # path -> text (None: missing), from read()
        self.listeners = []
        self.pending = {}     # request id -> callback(reply)
        self.spec = SPEC      # what self.service was opened with; see install()
        self.service = service or connect()

    def close(self):
        self.service.close()

    def send(self, msg, on_reply=None):
        try:
            rid = self.service.send(json.dumps(msg).encode())
        except (rps.ServiceUnavailable, rps.QueueFull):
            return  # worker down or behind: drop, the next tick resends
        if on_reply is not None:
            self.pending[rid] = on_reply
            if len(self.pending) > 128:  # replies that will never come
                self.pending.pop(min(self.pending))

    def write(self, path, text):
        self.send({"op": "write", "path": str(path), "text": text})

    def delete(self, path):
        self.send({"op": "unlink", "path": str(path)})

    def request(self, msg, callback):
        self.send(msg, callback)

    def read(self, path):
        self.send({"op": "read", "path": str(path)}, self._on_read)

    def branch(self, wd):
        return self.branches.get(wd, "")

    def remote(self, wd):
        return self.remotes.get(wd, "")

    def _on_read(self, msg):
        self.files[msg.get("path")] = msg.get("text")

    def _on_panes(self, msg):
        self.procs = {int(k): v for k, v in msg.get("procs", {}).items()}
        self.groups = {int(k): v for k, v in msg.get("groups", {}).items()}
        self.branches.update(msg.get("branches", {}))
        self.remotes.update(msg.get("remotes", {}))
        if len(self.branches) > 256:
            self.branches = dict(msg.get("branches", {}))
            self.remotes = dict(msg.get("remotes", {}))
        self._panes_arrived = True

    def request_panes(self, _timer_id=None):
        from kitty.window import path_from_osc7_url
        panes = []
        for w in list(self.boss.window_id_map.values()):
            child = w.child
            try:
                pgid = os.tcgetpgrp(child.child_fd)  # an ioctl on kitty's own pty
            except (OSError, TypeError):
                pgid = -1
            reported = w.screen.last_reported_cwd
            panes.append({"pid": child.pid, "pgid": pgid,
                          "osc7": path_from_osc7_url(reported) if reported else ""})
        self.send({"op": "panes", "panes": panes}, self._on_panes)

    def poll(self, _timer_id=None):
        self._panes_arrived = False
        for _ in range(MAX_REPLIES_PER_TICK):
            reply = self.service.try_recv()
            if reply is None:
                break
            _release_rayon()
            callback = self.pending.pop(reply.request_id, None)
            if callback is None or reply.payload is None:
                continue  # fire-and-forget ack, or the connection dropped
            try:
                callback(json.loads(reply.payload))
            except Exception:
                pass
        if self._panes_arrived:
            for f in list(self.listeners):
                try:
                    f()
                except Exception:
                    pass

    @contextmanager
    def offline(self):
        """Answer kitty.child's /proc lookups from the worker's last reply.

        kitty reaches /proc only through these kitty.child functions, so for
        the duration nothing kitty does on our behalf can block. A group is
        assumed to hold just its leader (pid == pgid), which is what the
        worker resolved; unknown pids raise, and kitty falls back to what it
        already holds in memory (argv, the launch cwd).
        """
        import kitty.child as kc
        procs = self.procs
        groups = self.groups

        def field(pid, key):
            info = procs.get(pid)
            if info is None or not info.get(key):
                raise OSError(f"kitty-worker has no {key} for {pid}")
            return info[key]

        def members(pgid):
            pids = groups.get(pgid)
            if pids:
                return pids
            return [pgid] if pgid in procs else []

        class GroupMap(dict):
            def __missing__(self, pgid):
                return members(pgid)

        swap = {
            "cmdline_of_pid": lambda pid: field(pid, "cmdline"),
            "cwd_of_process": lambda pid: field(pid, "cwd"),
            "abspath_of_exe": lambda pid: field(pid, "exe"),
            "environ_of_process": lambda pid: field(pid, "environ"),
            "process_group_map": GroupMap,
            "processes_in_group": members,
        }
        saved = {k: getattr(kc, k) for k in swap if hasattr(kc, k)}
        for k in saved:
            setattr(kc, k, swap[k])
        try:
            yield
        finally:
            for k, v in saved.items():
                setattr(kc, k, v)


def get():
    from kitty.boss import get_boss
    return getattr(get_boss(), "kitty_worker", None)


def install():
    from kitty.boss import get_boss
    from kitty.fast_data_types import add_timer, remove_timer
    boss = get_boss()
    if boss is None:
        return None
    old = getattr(boss, "kitty_worker", None)
    for name in ("kitty_worker_poll_timer", "kitty_worker_panes_timer"):
        if (t := getattr(boss, name, None)) is not None:
            remove_timer(t)
    # Keep the live connection across a reload (an older Client, from before
    # the move to running-process, has none and is replaced). One opened with
    # different settings is replaced too, or an open kitty would keep them.
    service = getattr(old, "service", None)
    if getattr(old, "spec", None) != SPEC:
        service = None
    client = Client(boss, service)
    if old is not None:
        # Keep what is known across a reload; listeners re-register themselves.
        client.procs, client.branches, client.files = old.procs, old.branches, old.files
        client.groups = getattr(old, "groups", {})
        client.remotes = getattr(old, "remotes", {})
        if service is not None:
            client.pending = old.pending
        elif hasattr(old, "close"):
            old.close()
    boss.kitty_worker = client
    boss.kitty_worker_poll_timer = add_timer(client.poll, POLL_INTERVAL, True)
    boss.kitty_worker_panes_timer = add_timer(client.request_panes, PANES_INTERVAL, True)
    client.request_panes()
    return client
