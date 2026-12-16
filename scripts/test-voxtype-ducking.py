"""Playback ducking must restore levels without overriding manual changes."""
import os
import runpy
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, call, patch

REPO = Path(__file__).resolve().parents[1]
module = runpy.run_path(str(REPO / 'system/voxtype-ducking.py'))
DUCK_WAIT_SH = REPO / 'system/voxtype-duck-wait.sh'
Ducker = module['Ducker']


class DuckingTests(unittest.TestCase):
    def preparation(self, statuses):
        main = module['main']
        duck = Mock()
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(main.__globals__, {
                'Ducker': Mock(return_value=duck),
                'watcher_running': Mock(side_effect=statuses),
            }), patch.dict('os.environ', {'XDG_RUNTIME_DIR': directory}), patch(
                'sys.argv', ['ducker', '--prepare']
            ):
                main()
        return duck

    def test_prepare_respects_stopped_watcher(self):
        duck = self.preparation([False])
        duck.update.assert_not_called()

    def test_prepare_restores_if_watcher_stops_during_preparation(self):
        duck = self.preparation([True, False])
        self.assertEqual(duck.update.call_args_list, [call(True), call(False)])

    def test_prepare_and_watcher_do_not_double_duck(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'levels.json'
            nodes = {'speaker': {'id': 10, 'volumes': [0.5, 0.25]}}
            def change(node, volumes):
                nodes['speaker']['volumes'] = volumes
            watcher = Ducker(path, lambda: nodes, change)
            hook = Ducker(path, lambda: nodes, change)
            hook.update(True)
            watcher.reload()
            watcher.update(True)
            self.assertEqual(nodes['speaker']['volumes'], [0.125, 0.0625])
            watcher.update(False)
            self.assertEqual(nodes['speaker']['volumes'], [0.5, 0.25])

    def test_watcher_recovers_preparation_it_did_not_observe(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'levels.json'
            nodes = {'speaker': {'id': 10, 'volumes': [0.5]}}
            def change(node, volumes):
                nodes['speaker']['volumes'] = volumes
            watcher = Ducker(path, lambda: nodes, change)
            Ducker(path, lambda: nodes, change).update(True)
            # A failed or very short capture may return to idle between polls.
            watcher.reload()
            watcher.update(False)
            self.assertEqual(nodes['speaker']['volumes'], [0.5])
            self.assertEqual(watcher.saved, {})

    def test_restore_balance_and_device_added_during_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            nodes = {'speaker': {'id': 10, 'volumes': [0.5, 0.25]}}
            def change(node, volumes):
                next(n for n in nodes.values() if n['id'] == node)['volumes'] = volumes
            duck = Ducker(Path(directory) / 'levels.json', lambda: nodes, change)
            duck.update(True)
            self.assertEqual(nodes['speaker']['volumes'], [0.125, 0.0625])
            duck.update(True)
            self.assertEqual(nodes['speaker']['volumes'], [0.125, 0.0625])
            nodes['headphones'] = {'id': 11, 'volumes': [1.0, 1.0]}
            duck.update(True)
            self.assertEqual(nodes['headphones']['volumes'], [0.25, 0.25])
            duck.update(False)
            self.assertEqual(nodes['speaker']['volumes'], [0.5, 0.25])
            self.assertEqual(nodes['headphones']['volumes'], [1.0, 1.0])
            self.assertEqual(duck.saved, {})

    def test_manual_volume_changes_win(self):
        with tempfile.TemporaryDirectory() as directory:
            nodes = {'speaker': {'id': 10, 'volumes': [0.5, 0.5]}}
            def change(node, volumes):
                nodes['speaker']['volumes'] = volumes
            duck = Ducker(Path(directory) / 'levels.json', lambda: nodes, change)
            duck.update(True)
            nodes['speaker']['volumes'] = [0.3, 0.3]
            duck.update(False)
            self.assertEqual(nodes['speaker']['volumes'], [0.3, 0.3])

    def test_crash_recovery_and_reconnected_device_use_name_not_reused_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'levels.json'
            nodes = {'speaker': {'id': 10, 'volumes': [0.5, 0.5]}}
            def change(node, volumes):
                nodes['speaker']['volumes'] = volumes
            duck = Ducker(path, lambda: nodes, change)
            duck.update(True)
            del nodes['speaker']
            recovered = Ducker(path, lambda: nodes, change)
            recovered.update(False)
            self.assertIn('speaker', recovered.saved)
            nodes['speaker'] = {'id': 99, 'volumes': [0.125, 0.125]}
            recovered.update(False)
            self.assertEqual(nodes['speaker']['volumes'], [0.5, 0.5])


class DuckWaitWrapperTests(unittest.TestCase):
    def _run_wrapper(self, watcher_active, flag_content, max_polls=3):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            fake_systemctl = tmp / 'systemctl'
            fake_systemctl.write_text(f"#!/bin/sh\nexit {0 if watcher_active else 3}\n")
            fake_systemctl.chmod(0o755)

            uv_log = tmp / 'uv.argv'
            fake_uv = tmp / 'uv'
            fake_uv.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{uv_log}'\nexit 0\n")
            fake_uv.chmod(0o755)

            flag = tmp / 'levels.ducked'
            if flag_content is not None:
                flag.write_text(flag_content)

            env = {
                'PATH': os.environ['PATH'],
                'XDG_RUNTIME_DIR': str(tmp),
                'VOXTYPE_SYSTEMCTL_BIN': str(fake_systemctl),
                'VOXTYPE_UV_BIN': str(fake_uv),
                'VOXTYPE_DUCKING_SCRIPT': '/fake/voxtype-ducking.py',
                'VOXTYPE_DUCKED_FLAG': str(flag),
                'VOXTYPE_DUCK_POLL_INTERVAL': '0.005',
                'VOXTYPE_DUCK_MAX_POLLS': str(max_polls),
            }
            t0 = time.monotonic()
            res = subprocess.run([str(DUCK_WAIT_SH)], env=env, capture_output=True, text=True, check=False)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            uv_argv = uv_log.read_text().splitlines() if uv_log.exists() else None
            return res, elapsed_ms, uv_argv

    def test_fast_path_returns_immediately_when_flag_is_one_without_newline(self):
        res, elapsed_ms, uv_argv = self._run_wrapper(watcher_active=True, flag_content='1')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIsNone(uv_argv)
        self.assertLess(elapsed_ms, 50.0)

    def test_stopped_watcher_exits_zero_without_uv_fallback(self):
        res, _elapsed_ms, uv_argv = self._run_wrapper(watcher_active=False, flag_content='0')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIsNone(uv_argv)

    def test_active_watcher_timeout_falls_back_to_uv_prepare(self):
        res, _elapsed_ms, uv_argv = self._run_wrapper(watcher_active=True, flag_content='0', max_polls=2)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            uv_argv,
            [
                'run', '--no-project', '--quiet',
                '--python-preference', 'only-managed',
                '--script', '/fake/voxtype-ducking.py',
                '--prepare',
            ],
        )


if __name__ == '__main__':
    unittest.main()
