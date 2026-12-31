"""Unit tests for guard.py's meeting detection, against a fake /proc."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import guard

HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"
HOST_NS = "net:[4026531833]"
SANDBOX_NS = "net:[4026537458]"
UID = 1000


def row(remote: str, inode: int) -> str:
    return (f"   1: 0100007F:8961 {remote} 01 00000000:00000000 00:00000000 00000000"
            f"  1000        0 {inode} 2 0 0")


class ZoomInMeetingTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc = Path(tmp.name)
        self.procs: dict[int, tuple[int, str, bool]] = {}

    def add(self, pid: int, netns: str, inodes: tuple[int, ...] = (), *,
            exe: str = "/opt/zoom/ZoomWebviewHost", mine: bool = True, **tables: str) -> None:
        base = self.proc / str(pid)
        for d in ("fd", "ns", "net"):
            (base / d).mkdir(parents=True)
        os.symlink(exe, base / "exe")
        os.symlink(netns, base / "ns/net")
        for n, inode in enumerate(inodes):
            os.symlink(f"socket:[{inode}]", base / f"fd/{n}")
        for table in ("udp", "udp6", "tcp", "tcp6"):
            rows = tables.get(table, "")
            (base / "net" / table).write_text(f"{HEADER}\n{rows}\n" if rows else f"{HEADER}\n")
        self.procs[pid] = (1, os.path.basename(exe), mine)

    def in_meeting(self) -> bool:
        return guard.zoom_in_meeting(UID, self.procs, str(self.proc))

    def test_meeting_seen_when_a_sandboxed_webview_is_scanned_last(self) -> None:
        # 2026-12-31 (#108): the renderer's empty netns hid the live call.
        self.add(6054, HOST_NS, (99001,), exe="/opt/zoom/zoom", udp=row("8A0AC390:2261", 99001))
        self.add(1725721, SANDBOX_NS, (99500,))
        self.assertTrue(self.in_meeting())

    def test_meeting_seen_when_a_sandboxed_webview_is_scanned_first(self) -> None:
        self.add(100, SANDBOX_NS, (99500,))
        self.add(6054, HOST_NS, (99001,), exe="/opt/zoom/zoom", udp=row("8A0AC390:2261", 99001))
        self.assertTrue(self.in_meeting())

    def test_tcp_media_port_counts_when_udp_is_blocked(self) -> None:
        self.add(6054, HOST_NS, (99003,), exe="/opt/zoom/zoom", tcp=row("8A0AC390:2261", 99003))
        self.add(1725721, SANDBOX_NS, (99500,))
        self.assertTrue(self.in_meeting())

    def test_idle_zoom_is_not_a_meeting(self) -> None:
        # HTTPS only; the UDP socket in the same table belongs to another program.
        self.add(6054, HOST_NS, (99002,), exe="/opt/zoom/zoom",
                 tcp=row("4804E086:01BB", 99002), udp=row("8A0AC390:2261", 77777))
        self.add(1725721, SANDBOX_NS, (99500,))
        self.assertFalse(self.in_meeting())

    def test_other_programs_and_users_are_ignored(self) -> None:
        self.add(10, HOST_NS, (99001,), exe="/usr/bin/firefox", udp=row("8A0AC390:2261", 99001))
        self.add(11, HOST_NS, (99002,), exe="/opt/zoom/zoom", mine=False, udp=row("8A0AC390:2261", 99002))
        self.assertFalse(self.in_meeting())

    def test_a_process_that_exits_mid_scan_does_not_hide_the_call(self) -> None:
        self.add(6054, HOST_NS, (99001,), exe="/opt/zoom/zoom", udp=row("8A0AC390:2261", 99001))
        self.procs[9999] = (1, "ZoomWebviewHost", True)
        self.assertTrue(self.in_meeting())


if __name__ == "__main__":
    unittest.main()
