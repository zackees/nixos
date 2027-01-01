# /// script
# requires-python = ">=3.12"
# dependencies = ["running-process==4.10.17"]
# ///
"""kitty-worker: does kitty's blocking work so kitty's main thread never does.

Everything our code runs inside kitty runs on kitty's main thread, the one
that draws every terminal. A /proc read that waits on a busy process's
memory map, or a file write queued behind the ext4 journal, freezes every
terminal for as long as it takes (2026-10-25: up to 1.3 s every 5 s). So
kitty-side code only sends requests here and reads replies on a later tick;
see kitty_async.py for that half.

Transport: running-process's supervised service (running_process_service),
service "kitty-worker" on private-use payload protocol 0xF0B7. It owns the
single-instance endpoint, the identity file kitty's client health-probes, and
request-id matching. Every request gets a reply; for write/unlink it is {}.

Protocol: one JSON object per request.
  {"op": "panes", "panes": [{"pid": shell, "pgid": foreground group,
                             "osc7": dir or ""}]}
      -> {"op": "panes", "procs": {pid: {cmdline, cwd, exe}},
          "branches": {dir: branch}, "remotes": {dir: https url or ""}}
  {"op": "read", "path": p}  -> {"op": "read", "path": p, "text": t or null}
  {"op": "write", "path": p, "text": t}     atomic write, no reply
  {"op": "unlink", "path": p}                no reply
  {"op": "clip", "id": n}  -> {"id": n, "kind": "image", "path": saved, "size": bytes}
                              | {"id": n, "kind": "text"} | {"id": n, "error": e}
      An image on the clipboard is read with wl-paste, PNG re-encoded as
      quality-95 JPEG (Klipper's own JPEG is quality 75) and saved under
      ~/Pictures/kitty-pastes; kitty pastes the path. Text stays in kitty.
Reads and writes are confined to kitty's state and runtime directories.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from enum import Enum
from typing import NotRequired, TypedDict, cast

from running_process_service import ServiceSpec, serve

RUNTIME = os.environ["XDG_RUNTIME_DIR"]
STATE = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
PASTES = os.path.expanduser("~/Pictures/kitty-pastes")
WRITABLE = (os.path.join(STATE, "kitty-resurrect") + os.sep, RUNTIME + os.sep, PASTES + os.sep)
IMAGE_TYPES = (("image/png", "png"), ("image/jpeg", "jpg"), ("image/webp", "webp"),
               ("image/gif", "gif"))
BRANCH_MAX = 22
SPEC = ServiceSpec(name="kitty-worker", version="2", payload_protocol=0xF0B7)


# The wire records named in the protocol above. kitty_async.py keeps its own copies.
class PaneIn(TypedDict, total=False):
    pid: int
    pgid: int
    osc7: str


class Request(TypedDict, total=False):
    op: str
    panes: list[PaneIn]
    path: str
    text: str


class ProcInfo(TypedDict):
    cmdline: list[str]
    cwd: str
    exe: str
    resurrect_token: NotRequired[str]


class PanesReply(TypedDict):
    op: str
    procs: dict[str, ProcInfo]
    groups: dict[str, list[int]]
    branches: dict[str, str]
    remotes: dict[str, str]


class ReadReply(TypedDict):
    op: str
    path: str
    text: str | None


class ClipReply(TypedDict):
    op: str
    kind: str
    path: NotRequired[str]
    size: NotRequired[int]


class OpError(TypedDict):
    op: str | None
    error: str


class FatalError(TypedDict):
    error: str


class Op(Enum):
    """The request kinds in the protocol; parse_op() maps a wire string to one."""
    PANES = 1
    READ = 2
    WRITE = 3
    UNLINK = 4
    CLIP = 5


_WIRE_OPS = {"panes": Op.PANES, "read": Op.READ, "write": Op.WRITE,
             "unlink": Op.UNLINK, "clip": Op.CLIP}


def parse_op(op: str | None) -> Op | None:
    """The request kind for a wire op, or None for one this worker does not know."""
    return _WIRE_OPS.get(op) if op is not None else None


def parse_request(payload: bytes) -> Request:
    """The one place a request is parsed. Handlers read its fields by key.

    A payload that is not an object, or that lacks a field its handler needs,
    fails inside that handler (AttributeError, KeyError), which handle() answers
    with an error reply as before.
    """
    raw: object = json.loads(payload)
    # JSON object keys are always strings; each handler checks the values it reads.
    return cast(Request, raw)


def required(value: str | None, key: str) -> str:
    """A request field the handler cannot do without: missing raises KeyError, as a dict lookup does."""
    if value is None:
        raise KeyError(key)
    return value


def proc(pid: int) -> ProcInfo | None:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmdline = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
    except OSError:
        return None
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        cwd = ""
    try:
        exe = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        exe = ""
    return {"cmdline": cmdline, "cwd": cwd, "exe": exe}


def git_head(wd):
    """HEAD governing `wd`; a .git *file* is a worktree or submodule."""
    d = wd
    while True:
        g = os.path.join(d, ".git")
        if os.path.isdir(g):
            return os.path.join(g, "HEAD")
        if os.path.isfile(g):
            try:
                with open(g, encoding="utf-8", errors="replace") as f:
                    line = f.read(4096).strip()
            except OSError:
                return None
            if not line.startswith("gitdir:"):
                return None
            p = line[len("gitdir:"):].strip()
            return os.path.join(p if os.path.isabs(p) else os.path.join(d, p), "HEAD")
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def branch(wd):
    head = git_head(wd)
    if head is None:
        return ""
    try:
        with open(head, encoding="utf-8", errors="replace") as f:
            line = f.read(256).strip()
    except OSError:
        return ""
    if line.startswith("ref: refs/heads/"):
        name = line[len("ref: refs/heads/"):]
    elif line.startswith("ref: "):
        name = line[len("ref: "):]
    else:
        name = line[:7]  # detached: the short sha, as git shows it
    return name if len(name) <= BRANCH_MAX else name[:BRANCH_MAX - 1] + "…"


def remote(wd):
    """origin's web URL for the repo governing `wd`, or ''.

    git@host:o/r.git and ssh://git@host/o/r become https://host/o/r. A
    worktree's .git file points at <main>/.git/worktrees/<name>; its config
    is the main repo's, two levels up.
    """
    head = git_head(wd)
    if head is None:
        return ""
    gitdir = os.path.dirname(head)
    if os.path.basename(os.path.dirname(gitdir)) == "worktrees":
        gitdir = os.path.dirname(os.path.dirname(gitdir))
    url, section = "", ""
    try:
        with open(os.path.join(gitdir, "config"), encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line.startswith("["):
                    section = line
                elif section == '[remote "origin"]' and line.startswith("url"):
                    url = line.partition("=")[2].strip()
                    break
    except OSError:
        return ""
    m = re.match(r"(?:ssh://)?[^@/]+@([^:/]+)[:/](.+)", url) or re.match(r"https?://(?:[^@/]+@)?([^/]+)/(.+)", url)
    if not m:
        return ""
    path = m.group(2)
    path = path[:-4] if path.endswith(".git") else path
    return f"https://{m.group(1)}/{path.strip('/')}"


def env_var_of(pid, name):
    """Read a single env var value from /proc/<pid>/environ, or ''."""
    prefix = (name + "=").encode()
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            for item in f.read().split(b"\0"):
                if item.startswith(prefix):
                    return item[len(prefix):].decode("utf-8", errors="replace").strip()
    except OSError:
        return ""
    return ""


def direct_children(pid):
    try:
        with open(f"/proc/{pid}/task/{pid}/children", encoding="utf-8", errors="replace") as f:
            return [int(tok) for tok in f.read().split() if tok.isdigit()]
    except OSError:
        return []


def resurrect_token_of(pid):
    """Find CLUD_RESURRECT_TOKEN on `pid` or its direct child (agy/claude/codex).

    `clud` mints CLUD_RESURRECT_TOKEN via setenv() after execve(), so the
    kernel's /proc/<clud_pid>/environ only has it when passed from outside;
    its direct child always inherits it at execve().
    """
    tok = env_var_of(pid, "CLUD_RESURRECT_TOKEN")
    if tok:
        return tok
    for cpid in direct_children(pid)[:4]:
        tok = env_var_of(cpid, "CLUD_RESURRECT_TOKEN")
        if tok:
            return tok
    return ""


def pgrp_of(pid):
    """Process group id of `pid` from /proc/<pid>/stat, or None."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
            rest = f.read().rsplit(")", 1)[1].split()
        return int(rest[2])
    except (OSError, IndexError, ValueError):
        return None


def group_members(pgid, limit=16):
    """Members of process group `pgid` reachable via direct children.

    Restored kitty panes run `cmd_at_shell_startup` before bash enables
    interactive job control, so `clud` stays in bash's process group
    (`pgrp == tpgid == bash_pid`). Walking /proc/<pid>/task/<pid>/children
    finds it in O(1) procfs reads without scanning /proc, and stops before
    children that open their own session/pgrp (like agy/claude/codex).
    """
    members = [pgid]
    seen = {pgid}
    queue = [pgid]
    while queue and len(members) < limit:
        cur = queue.pop(0)
        for cpid in direct_children(cur):
            if len(members) >= limit:
                break
            if cpid > 0 and cpid not in seen and pgrp_of(cpid) == pgid:
                seen.add(cpid)
                members.append(cpid)
                queue.append(cpid)
    return members


def panes(msg: Request) -> PanesReply:
    procs: dict[str, ProcInfo] = {}
    groups: dict[str, list[int]] = {}
    dirs: set[str] = set()
    for p in msg.get("panes", []):
        pgid = p.get("pgid")
        pids: set[int] = set()
        pid_in = p.get("pid")
        if isinstance(pid_in, int) and pid_in > 0:
            pids.add(pid_in)
        if isinstance(pgid, int) and pgid > 0:
            if str(pgid) not in groups:
                groups[str(pgid)] = group_members(pgid)
            pids.update(groups[str(pgid)])
        for pid in pids:
            if str(pid) not in procs:
                if (info := proc(pid)) is not None:
                    cmdline = info.get("cmdline") or []
                    if cmdline and os.path.basename(cmdline[0]) == "clud":
                        tok = resurrect_token_of(pid)
                        if tok:
                            info["resurrect_token"] = tok
                    procs[str(pid)] = info
                    if info["cwd"]:
                        dirs.add(info["cwd"])
        osc7 = p.get("osc7")
        if osc7:
            dirs.add(osc7)
    # Drop any member whose proc() read raced with exit.
    groups = {k: [m for m in v if str(m) in procs] for k, v in groups.items()}
    return {"op": "panes", "procs": procs, "groups": groups,
            "branches": {d: branch(d) for d in dirs},
            "remotes": {d: remote(d) for d in dirs}}


def read(msg: Request) -> ReadReply:
    requested = required(msg.get("path"), "path")
    path = os.path.abspath(requested)
    text: str | None = None
    if path.startswith(WRITABLE):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read(1 << 20)
        except OSError:
            pass
    return {"op": "read", "path": requested, "text": text}


def write(msg: Request, kind: Op) -> None:
    path = os.path.abspath(required(msg.get("path"), "path"))
    if not path.startswith(WRITABLE):
        return
    if kind is Op.UNLINK:
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(required(msg.get("text"), "text"))
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def clip(msg: Request) -> ClipReply:
    types = subprocess.run(["wl-paste", "--list-types"], capture_output=True,
                           encoding="utf-8", errors="replace", timeout=5).stdout.split()
    for mime, ext in IMAGE_TYPES:
        if mime not in types:
            continue
        data = subprocess.run(["wl-paste", "--type", mime], capture_output=True,
                              timeout=20).stdout
        if not data:
            continue
        if ext == "png":
            # Screenshots paste as high-quality JPEG, not resized.
            data = subprocess.run(
                ["magick", "png:-", "-background", "white", "-alpha", "remove",
                 "-alpha", "off", "-sampling-factor", "4:4:4", "-quality", "95", "jpeg:-"],
                input=data, capture_output=True, timeout=30, check=True).stdout
            ext = "jpg"
        os.makedirs(PASTES, exist_ok=True)
        # Unique per paste: rapid pastes never overwrite an earlier image.
        fd, path = tempfile.mkstemp(dir=PASTES, prefix="paste-", suffix="." + ext)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return {"op": "clip", "kind": "image", "path": path, "size": len(data)}
    return {"op": "clip", "kind": "text"}


def handle(payload: bytes) -> bytes:
    try:
        msg = parse_request(payload)
        op = msg.get("op")
        kind = parse_op(op)
        if kind in (Op.WRITE, Op.UNLINK):
            write(msg, kind)
            return b"{}"
        reply = {Op.PANES: panes, Op.READ: read, Op.CLIP: clip}.get(kind) if kind is not None else None
        if reply is None:
            unknown: OpError = {"op": op, "error": "unknown op"}
            return json.dumps(unknown).encode()
        try:
            out = reply(msg)
        except (OSError, subprocess.SubprocessError) as e:
            failed: OpError = {"op": op, "error": str(e)}
            out = failed
        return json.dumps(out).encode()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        print(f"kitty-worker: {type(e).__name__}: {e}", file=sys.stderr)
        fatal: FatalError = {"error": f"{type(e).__name__}: {e}"}
        return json.dumps(fatal).encode()


def main():
    # Worker threads, so one /proc read stuck on a busy process delays
    # nothing else; replies go back out of order, matched by request id.
    serve(SPEC, handle, workers=4)


if __name__ == "__main__":
    main()
