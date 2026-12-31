# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""State-machine tests for zoom_guard: uv run --script test_zoom_guard.py"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zoom_guard as g  # noqa: E402

H = 3600
CLEAN = {"Result": "success", "ExecMainCode": "exited", "ExecMainStatus": "0"}
SEGV = {"Result": "signal", "ExecMainCode": "killed", "ExecMainStatus": "SEGV"}
DUMP = {"Result": "core-dump", "ExecMainCode": "dumped", "ExecMainStatus": "ABRT"}
ERR = {"Result": "exit-code", "ExecMainCode": "exited", "ExecMainStatus": "1"}
TERM = {"Result": "signal", "ExecMainCode": "killed", "ExecMainStatus": "TERM"}


def run(state, now, why, lived=g.GOOD_S):
    rank, _ = g.decide(state, now)
    return g.record(state, rank, why, now, lived)


def test_quick_relaunches_never_demote():
    s = g.empty()
    for i in range(5):
        s, a = run(s, 1000 + i * 10, g.classify(CLEAN, 5), lived=5)
        assert a == "ok", a
    assert s["rank"] == 0


def test_two_early_failures_in_window_demote():
    s, a = run(g.empty(), 1000, g.classify(ERR, 10), lived=10)
    assert a == "counted"
    s, a = run(s, 1300, g.classify(DUMP, 10), lived=10)
    assert a == "demoted" and s["rank"] == 1 and s["pinned_until"] == 1300 + g.PIN_S


def test_failures_far_apart_do_not_demote():
    s, _ = run(g.empty(), 1000, "early-exit", lived=10)
    s, a = run(s, 1000 + g.WINDOW_S + 1, "early-exit", lived=10)
    assert a == "counted" and s["rank"] == 0


def test_long_lived_segv_still_counts_but_alone_does_not_demote():
    why = g.classify(SEGV, 3 * H)
    assert why == "crash"
    s, a = run(g.empty(), 1000, why, lived=3 * H)
    assert a == "counted" and s["rank"] == 0


def test_long_lived_error_exit_is_not_a_failure():
    assert g.classify(ERR, 3 * H) is None


def test_user_quit_is_clean():
    assert g.classify(CLEAN, 2) is None
    assert g.classify(TERM, 2) is None


def test_restart_is_failure():
    assert g.classify({**CLEAN, "NRestarts": "1"}, 500) == "restart"


def test_llvmpipe_demotes_at_once():
    s, a = run(g.empty(), 1000, "llvmpipe", lived=60)
    assert a == "demoted" and s["rank"] == 1


def test_pin_then_probe_then_promote():
    s, _ = run(g.empty(), 1000, "llvmpipe")
    assert g.decide(s, 1000 + H) == (1, False)
    assert g.decide(s, 1000 + g.PIN_S) == (0, True)
    s, a = run(s, 1000 + g.PIN_S, None, lived=g.GOOD_S)
    assert a == "promoted" and s["rank"] == 0 and s["pinned_until"] == 0


def test_failed_probe_repins():
    s, _ = run(g.empty(), 1000, "llvmpipe")
    t = 1000 + g.PIN_S
    s, a = run(s, t, "llvmpipe")
    assert a == "demoted" and s["rank"] == 1 and s["pinned_until"] == t + g.PIN_S


def test_floor_only_notifies():
    s = {**g.empty(), "rank": g.FLOOR, "pinned_until": 10**12}
    s, _ = run(s, 1000, "crash", lived=10)
    s, a = run(s, 1100, "crash", lived=10)
    assert a == "floor" and s["rank"] == g.FLOOR


def test_floor_llvmpipe_is_expected_not_checked():
    assert not g.PROFILES[g.FLOOR]["gpu"]


def test_bad_state_resets():
    assert g.valid(None) == g.empty()
    assert g.valid({"v": 99, "rank": 1}) == g.empty()
    assert g.valid({"v": 1, "rank": 7})["rank"] == 0


def test_pruning():
    s, _ = run(g.empty(), 1000, "early-exit", lived=10)
    s, _ = run(s, 1000 + g.PRUNE_S + 1, None, lived=5)
    assert s["failures"] == []


def test_step_down_and_floor():
    s, a = g.step_down(g.empty(), 1000)
    assert a == "demoted" and s["rank"] == 1
    s, a = g.step_down(s, 1001)
    assert a == "floor" and s["rank"] == g.FLOOR


def test_good_run_clears_rank_failures():
    s, _ = run(g.empty(), 1000, "early-exit", lived=10)
    s, a = run(s, 1100, None, lived=g.GOOD_S)
    assert a == "ok" and s["failures"] == [] and s["good_at"] == 1100


def test_show_system_titlebar_enabled_in_all_profiles():
    for profile in g.PROFILES:
        assert profile["conf"].get("xwayland") == "true", profile["name"]
        assert profile["conf"].get("showSystemTitlebar") == "true", profile["name"]


def test_launcher_default_matches_rank0_profile():
    launcher = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zoom-launch.sh")
    with open(launcher) as f:
        text = f.read()
    start = text.index("default='") + len("default='")
    end = text.index("'", start)
    default_lines = text[start:end].splitlines()
    p0 = g.PROFILES[0]
    expected = [f"PROFILE {p0['name']} 0"]
    expected += [f"ENV {k} {v}" for k, v in p0["env"]]
    expected += [f"CONF {k} {v}" for k, v in p0["conf"].items()]
    assert default_lines == expected, (default_lines, expected)


def test_classify_numeric_systemd_codes():
    # systemctl --user show reports numeric ExecMainCode (2=killed, 3=dumped)
    # and numeric signal numbers (9=SIGKILL, 15=SIGTERM, 11=SIGSEGV, 6=SIGABRT).
    assert g.classify({"Result": "signal", "ExecMainCode": "2", "ExecMainStatus": "9"}, 5) is None
    assert g.classify({"Result": "signal", "ExecMainCode": "2", "ExecMainStatus": "15"}, 5) is None
    assert g.classify({"Result": "signal", "ExecMainCode": "2", "ExecMainStatus": "11"}, 3 * H) == "crash"
    assert g.classify({"Result": "core-dump", "ExecMainCode": "3", "ExecMainStatus": "6"}, 3 * H) == "crash"


def test_parse_syscall_and_mutex_futex_wait():
    # Captured live from deadlocked Zoom PID 6407 main thread (__lll_lock_wait).
    deadlocked = "202 0x79bc86c0c2a8 0x80 0x2 0x0 0x0 0x0 0x7fff68eb5e78 0x79bccc29aa2f\n"
    assert g.is_mutex_futex_wait(g.parse_syscall(deadlocked)) == 0x79bc86c0c2a8

    # Captured live from healthy Zoom PID 1051412 main thread (ppoll event loop).
    healthy = "271 0x7aca33d63000 0x3 0x7ffed8c711c0 0x0 0x8 0x0 0x7ffed8c71148 0x7aca3d89aa2f\n"
    assert g.is_mutex_futex_wait(g.parse_syscall(healthy)) is None

    # Normal condvar wait (FUTEX_WAIT_BITSET_PRIVATE 0x89) is NOT a mutex deadlock.
    condvar = "202 0x7aca1e043d28 0x89 0x0 0x0 0x0 0x0 0x0 0x0\n"
    assert g.is_mutex_futex_wait(g.parse_syscall(condvar)) is None

    # Timed futex wait (arg3 != 0) is NOT an unbounded mutex deadlock.
    timed = "202 0x79bc86c0c2a8 0x80 0x2 0x7fff1234 0x0 0x0 0x0 0x0\n"
    assert g.is_mutex_futex_wait(g.parse_syscall(timed)) is None

    assert g.is_mutex_futex_wait(g.parse_syscall("running\n")) is None


def test_diagnose_main_thread_deadlock():
    dead_ml = [
        g.parse_syscall("219 0x79bc9600b260 0x1 0xffffffffffffffff"),
        g.parse_syscall("219 0x79bc86c0b260 0x1 0xffffffffffffffff"),
    ]
    samples = [
        (0x79bc86c0c2a8, 183601),
        (0x79bc86c0c2a8, 183601),
        (0x79bc86c0c2a8, 183601),
    ]
    # Stuck on same mutex with zero context-switch progress AND PA corroboration -> deadlocked.
    assert g.diagnose_live_zoom(
        samples,
        zoom_start_us=710_000_000,
        pw_pulse_start_us=2_287_988_553,
        threaded_ml_syscalls=dead_ml,
    ) == "main-thread-deadlock"

    # Uncorroborated futex wait (no PA restart and no disconnected threaded-ml)
    # must NOT false-trigger under heavy build load.
    assert g.diagnose_live_zoom(samples) is None

    # Context switches advancing -> still making progress, not deadlocked.
    progressing = [
        (0x79bc86c0c2a8, 183601),
        (0x79bc86c0c2a8, 183605),
        (0x79bc86c0c2a8, 183610),
    ]
    assert g.diagnose_live_zoom(
        progressing,
        threaded_ml_syscalls=dead_ml,
    ) is None

    # Different mutex addresses -> not wedged on a single lock.
    different_locks = [
        (0x79bc86c0c2a8, 183601),
        (0x79bc86c0c999, 183601),
    ]
    assert g.diagnose_live_zoom(
        different_locks,
        threaded_ml_syscalls=dead_ml,
    ) is None

    # Single sample alone must never declare deadlock.
    assert g.diagnose_live_zoom(
        [(0x79bc86c0c2a8, 183601)],
        threaded_ml_syscalls=dead_ml,
    ) is None


def test_diagnose_pulseaudio_orphaned():
    # Captured live from PID 6407 after pipewire-pulse.service restarted:
    # Zoom started at 710s, pipewire-pulse restarted at 2288s, both threaded-ml
    # threads dropped to nfds=1 (only wakeup pipe, PulseAudio fd gone).
    dead_ml = [
        g.parse_syscall("219 0x79bc9600b260 0x1 0xffffffffffffffff"),
        g.parse_syscall("219 0x79bc86c0b260 0x1 0xffffffffffffffff"),
    ]
    assert g.diagnose_live_zoom(
        [(None, 100)],
        zoom_start_us=710_000_000,
        pw_pulse_start_us=2_287_988_553,
        threaded_ml_syscalls=dead_ml,
    ) == "pulseaudio-orphaned"

    # Captured live from healthy PID 1051412 (Zoom started after pipewire-pulse,
    # both threaded-ml threads polling nfds=2).
    healthy_ml = [
        g.parse_syscall("7 0x7aca16e0b260 0x2 0xffffffffffffffff"),
        g.parse_syscall("7 0x7aca0700b260 0x2 0xffffffffffffffff"),
    ]
    assert g.diagnose_live_zoom(
        [(None, 100)],
        zoom_start_us=3_453_440_000,
        pw_pulse_start_us=2_287_988_553,
        threaded_ml_syscalls=healthy_ml,
    ) is None

    # Zoom older than pipewire-pulse, but threaded-ml has nfds=2 -> healthy.
    assert g.diagnose_live_zoom(
        [(None, 100)],
        zoom_start_us=710_000_000,
        pw_pulse_start_us=2_287_988_553,
        threaded_ml_syscalls=healthy_ml,
    ) is None

    # threaded-ml has nfds=1, but pipewire-pulse did NOT restart after Zoom -> wait.
    assert g.diagnose_live_zoom(
        [(None, 100)],
        zoom_start_us=3_453_440_000,
        pw_pulse_start_us=2_287_988_553,
        threaded_ml_syscalls=dead_ml,
    ) is None


def test_parse_proc_start_us_handles_parens_in_comm():
    stat = "1051412 (zoom (main)) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 345344 0"
    assert g.parse_proc_start_us(stat, 100) == 3_453_440_000


def test_launcher_checks_live_zoom_before_forwarding():
    launcher = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zoom-launch.sh")
    with open(launcher) as f:
        text = f.read()
    assert "--recover" not in text, "zoom-launch.sh must never silently auto-kill Zoom"
    assert "check-live" in text
    assert "--default-cancel" in text, "zenity prompt must default to keeping Zoom running"
    assert "@guard@ recover" in text


def test_in_meeting_never_diagnosed_for_kill():
    deadlocked_samples = [
        (0x79bc86c0c2a8, 183601),
        (0x79bc86c0c2a8, 183601),
        (0x79bc86c0c2a8, 183601),
    ]
    dead_ml = [
        g.parse_syscall("219 0x79bc9600b260 0x1 0xffffffffffffffff"),
        g.parse_syscall("219 0x79bc86c0b260 0x1 0xffffffffffffffff"),
    ]
    assert g.diagnose_live_zoom(
        deadlocked_samples,
        zoom_start_us=710_000_000,
        pw_pulse_start_us=2_287_988_553,
        threaded_ml_syscalls=dead_ml,
        in_meeting=True,
    ) is None


def test_has_meeting_socket():
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"
    udp_row = "  12: 8901A8C0:8961 3F0BC390:2261 01 00000000:00000000 00:00000000 00000000  1000        0 99001 2 0 0"
    tcp_443 = "   1: 8901A8C0:83AE 4804E086:01BB 01 00000000:00000000 00:00000000 00000000  1000        0 99002 1 0 0"
    tcp_8801 = "   2: 8901A8C0:83AF 3F0BC390:2261 01 00000000:00000000 00:00000000 00000000  1000        0 99003 1 0 0"

    assert g.has_meeting_socket({"99001"}, {"udp": f"{header}\n{udp_row}\n"}) is True
    assert g.has_meeting_socket({"99002"}, {"tcp": f"{header}\n{tcp_443}\n"}) is False
    assert g.has_meeting_socket({"99003"}, {"tcp": f"{header}\n{tcp_8801}\n"}) is True
    assert g.has_meeting_socket({"99999"}, {"udp": f"{header}\n{udp_row}\n"}) is False


def test_meeting_seen_past_a_sandboxed_webview_in_its_own_netns():
    # nixos#108: only the last process's netns was read, and Zoom's webview
    # renderers run in an empty one, so a live call looked idle.
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"
    udp_row = "  12: 8901A8C0:8961 3F0BC390:2261 01 00000000:00000000 00:00000000 00000000  1000        0 99001 2 0 0"
    links = {
        "/proc/6054/fd/3": "socket:[99001]", "/proc/6054/ns/net": "net:[1]",
        "/proc/9000/fd/3": "socket:[99500]", "/proc/9000/ns/net": "net:[2]",
    }
    real = (g.zoom_cgroup_pids, g.os.listdir, g.os.readlink, g.read_text)
    try:
        g.os.listdir = lambda path: ["3"]
        g.os.readlink = lambda path: links[path]
        for order in ([6054, 9000], [9000, 6054]):
            g.zoom_cgroup_pids = lambda pid, order=order: order
            g.read_text = lambda path: f"{header}\n{udp_row}\n" if path == "/proc/6054/net/udp" else f"{header}\n"
            assert g.is_zoom_in_meeting(6054) is True, order
            g.read_text = lambda path: f"{header}\n"
            assert g.is_zoom_in_meeting(6054) is False, order
    finally:
        g.zoom_cgroup_pids, g.os.listdir, g.os.readlink, g.read_text = real


def test_watch_never_kills_zoom_in_background():
    import inspect
    src = inspect.getsource(g.cmd_watch)
    assert "recover_zoom" not in src, "cmd_watch must never kill Zoom in the background"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"{len(tests)} passed")
