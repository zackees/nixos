"""Run with: kitty +runpy 'import runpy; runpy.run_path("scripts/test-kitty-split-guards.py")'."""
from contextlib import contextmanager
from pathlib import Path
import runpy
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

import kitty.child as kc
from kitty.fast_data_types import (
    GLFW_FKEY_F5,
    GLFW_MOD_ALT,
    GLFW_MOD_CONTROL,
    GLFW_PRESS,
    GLFW_REPEAT,
    KeyEvent,
    SingleKey,
)
from kitty.keys import Mappings
from kitty.options.utils import KeyDefinition
from kitty.window import CwdRequest

ROOT = Path(__file__).resolve().parents[1]
TAB_BAR_PATH = ROOT / 'home' / 'kitty' / 'tab_bar.py'
CHECK_KITTY_SIDE = ROOT / 'system' / 'kitty-worker' / 'check_kitty_side.py'

# Load tab_bar.py without touching live boss timers or kitty-worker sockets.
with patch('kitty.tab_bar.load_custom_draw_tab_module', create=True), \
     patch('os.path.isfile', return_value=False):
    TAB_BAR = runpy.run_path(str(TAB_BAR_PATH))


class _FakeMappings(Mappings):
    def __init__(self, keymap):
        self.keyboard_mode_stack = []
        self.keyboard_modes = {'': types.SimpleNamespace(keymap=keymap, sequence_keys=None, on_action='keep', on_unknown='beep')}
        self.global_shortcuts_map = {}
        self.combined = []

    def get_active_window(self):
        return None

    def combine(self, action_definition):
        self.combined.append(action_definition)
        return True


class _FakeWorker:
    def __init__(self, procs, groups=None):
        self.procs = procs
        self.groups = groups or {}
        self.offline_calls = 0

    @contextmanager
    def offline(self):
        self.offline_calls += 1
        procs = self.procs
        groups = self.groups

        def field(pid, key):
            info = procs.get(pid)
            if info is None or not info.get(key):
                raise OSError(f'missing {key} for {pid}')
            return info[key]

        def members(pgid):
            pids = groups.get(pgid)
            if pids:
                return pids
            return [pgid] if pgid in procs else []

        swap = {
            'cmdline_of_pid': lambda pid: field(pid, 'cmdline'),
            'cwd_of_process': lambda pid: field(pid, 'cwd'),
            'abspath_of_exe': lambda pid: field(pid, 'exe'),
            'processes_in_group': members,
        }
        saved = {k: getattr(kc, k) for k in swap}
        for k, v in swap.items():
            setattr(kc, k, v)
        try:
            yield
        finally:
            for k, v in saved.items():
                setattr(kc, k, v)


class SplitGuardsTest(unittest.TestCase):
    def setUp(self):
        TAB_BAR['_install_no_repeat_shortcuts']()
        TAB_BAR['_install_offline_cwd']()

    def test_no_repeat_action_detection(self):
        is_no_repeat = TAB_BAR['_is_no_repeat_action']
        self.assertTrue(is_no_repeat('launch --location=hsplit --cwd=current'))
        self.assertTrue(is_no_repeat('new_tab_with_cwd'))
        self.assertTrue(is_no_repeat('close_window_with_confirmation ignore-shell'))
        self.assertTrue(is_no_repeat('combine : clear_terminal scroll active : launch --cwd=current'))
        self.assertFalse(is_no_repeat('resize_window narrower'))
        self.assertFalse(is_no_repeat('change_font_size all +1.0'))
        self.assertFalse(is_no_repeat('neighboring_window left'))
        self.assertFalse(is_no_repeat(''))

    def test_f5_launch_fires_on_press_and_swallows_repeat(self):
        kd = KeyDefinition(False, SingleKey(0, False, GLFW_FKEY_F5), (), 'launch --location=hsplit --cwd=current')
        m = _FakeMappings({kd.trigger: [kd]})

        press = KeyEvent(key=GLFW_FKEY_F5, mods=0, action=GLFW_PRESS)
        rep = KeyEvent(key=GLFW_FKEY_F5, mods=0, action=GLFW_REPEAT)

        self.assertTrue(m.dispatch_possible_special_key(press))
        self.assertEqual(m.combined, ['launch --location=hsplit --cwd=current'])

        # Repeat must be consumed (True) without invoking launch again.
        self.assertTrue(m.dispatch_possible_special_key(rep))
        self.assertEqual(m.combined, ['launch --location=hsplit --cwd=current'])

    def test_repeatable_shortcut_still_repeats(self):
        mods = GLFW_MOD_ALT | GLFW_MOD_CONTROL
        kd = KeyDefinition(False, SingleKey(mods, False, ord('h')), (), 'resize_window narrower')
        m = _FakeMappings({kd.trigger: [kd]})

        rep = KeyEvent(key=ord('h'), mods=mods, action=GLFW_REPEAT)
        self.assertTrue(m.dispatch_possible_special_key(rep))
        self.assertEqual(m.combined, ['resize_window narrower'])

    def test_unmapped_key_repeat_passes_through(self):
        m = _FakeMappings({})
        rep = KeyEvent(key=ord('j'), mods=0, action=GLFW_REPEAT)
        self.assertFalse(m.dispatch_possible_special_key(rep))
        self.assertEqual(m.combined, [])

    def test_install_is_idempotent_across_reloads(self):
        orig_dispatch = Mappings.dispatch_possible_special_key.__wrapped__
        orig_cwd = CwdRequest.cwd_of_child.fget.__wrapped__
        orig_modify = CwdRequest.modify_argv_for_launch_with_cwd.__wrapped__

        TAB_BAR['_install_no_repeat_shortcuts']()
        TAB_BAR['_install_offline_cwd']()

        self.assertIs(Mappings.dispatch_possible_special_key.__wrapped__, orig_dispatch)
        self.assertIs(CwdRequest.cwd_of_child.fget.__wrapped__, orig_cwd)
        self.assertIs(CwdRequest.modify_argv_for_launch_with_cwd.__wrapped__, orig_modify)

    def test_cwd_request_uses_worker_offline_without_proc_scan(self):
        worker = _FakeWorker(
            procs={4242: {'cmdline': ['clud', '--antigravity'], 'cwd': '/home/niteris/dev/forge-ci/soldr2', 'exe': '/home/niteris/.local/bin/clud'}},
            groups={4242: [4242]},
        )
        fake_child = types.SimpleNamespace(
            child_fd=99,
            pid=4242,
            root_pid=4242,
            cwd='/home/niteris/dev/forge-ci/soldr2',
            argv=['bash'],
            foreground_processes=[],
            get_foreground_cwd=lambda oldest=False: kc.cwd_of_process(4242),
            current_cwd=None,
        )
        fake_win = types.SimpleNamespace(
            id=55,
            at_prompt=False,
            screen=types.SimpleNamespace(last_reported_cwd='file://nixos/home/niteris/dev/forge-ci/soldr2'),
            child=fake_child,
            child_is_remote=False,
            get_cwd_of_child=lambda oldest=False: kc.cwd_of_process(4242),
            ssh_kitten_cmdline=lambda: [] if not kc.processes_in_group(4242) else [],
        )
        fake_boss = types.SimpleNamespace(kitty_worker=worker, window_id_map={55: fake_win})
        req = CwdRequest(fake_win)

        def boom(*_args, **_kwargs):
            raise AssertionError('unexpected direct /proc scan on main thread')

        with patch('kitty.boss.get_boss', return_value=fake_boss), \
             patch('kitty.window.get_boss', return_value=fake_boss), \
             patch.object(kc, 'process_group_map', boom), \
             patch.object(kc, 'cwd_of_process', boom):
            self.assertEqual(req.cwd_of_child, '/home/niteris/dev/forge-ci/soldr2')
            argv = ['bash']
            req.modify_argv_for_launch_with_cwd(argv)
            self.assertEqual(argv, ['bash'])

        self.assertGreaterEqual(worker.offline_calls, 2)

    def test_cwd_request_falls_back_in_memory_for_brand_new_pane(self):
        # Worker has cached procs for other panes, but not yet for brand-new pid 9999.
        worker = _FakeWorker(procs={1: {'cmdline': ['bash'], 'cwd': '/', 'exe': '/bin/bash'}})
        fake_win = types.SimpleNamespace(
            id=70,
            at_prompt=False,
            screen=types.SimpleNamespace(last_reported_cwd=''),
            child=types.SimpleNamespace(cwd='/home/niteris/dev/forge-ci/soldr2'),
            child_is_remote=False,
            get_cwd_of_child=lambda oldest=False: None,
        )
        fake_boss = types.SimpleNamespace(kitty_worker=worker, window_id_map={70: fake_win})
        req = CwdRequest(fake_win)

        with patch('kitty.boss.get_boss', return_value=fake_boss), \
             patch('kitty.window.get_boss', return_value=fake_boss):
            self.assertEqual(req.cwd_of_child, '/home/niteris/dev/forge-ci/soldr2')

    def test_tab_bar_passes_kitty_main_thread_io_lint(self):
        proc = subprocess.run(['python3', str(CHECK_KITTY_SIDE), str(TAB_BAR_PATH)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


suite = unittest.defaultTestLoader.loadTestsFromTestCase(SplitGuardsTest)
result = unittest.TextTestRunner(verbosity=2).run(suite)
if not result.wasSuccessful():
    raise SystemExit(1)
