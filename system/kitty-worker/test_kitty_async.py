"""kitty_async's connection: cheap health probes, and no leaked RAYON limit."""
import os
import sys
import types
import unittest
from unittest import mock

_rps = sys.modules.setdefault("running_process_service", types.ModuleType("running_process_service"))
_rps.ServiceSpec = lambda **kw: kw
_rps.serve = lambda *a, **kw: None
_rps.ServiceUnavailable = type("ServiceUnavailable", (RuntimeError,), {})
_rps.QueueFull = type("QueueFull", (RuntimeError,), {})

import kitty_async as ka  # noqa: E402


class FakeService:
    def __init__(self):
        self.replies, self.closed = [], False

    def send(self, _payload):
        return 1

    def try_recv(self):
        return self.replies.pop(0) if self.replies else None

    def close(self):
        self.closed = True


class ConnectTest(unittest.TestCase):
    def setUp(self):
        self.seen = []

        def connect(_spec, queue_depth):
            self.seen.append(os.environ.get("RAYON_NUM_THREADS"))
            return FakeService()

        _rps.ServiceClient = types.SimpleNamespace(connect=connect)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("RAYON_NUM_THREADS", None)
        ka.connect.capped = False

    def test_probe_is_rare(self):
        self.assertGreaterEqual(ka.SPEC["health_interval"], 30)

    def test_rayon_is_capped_until_the_first_reply(self):
        client = ka.Client(boss=None)
        self.assertEqual(self.seen, ["1"])
        client.poll()
        self.assertEqual(os.environ.get("RAYON_NUM_THREADS"), "1")
        client.service.replies.append(types.SimpleNamespace(request_id=9, payload=None))
        client.poll()
        self.assertNotIn("RAYON_NUM_THREADS", os.environ)

    def test_the_users_own_value_survives(self):
        os.environ["RAYON_NUM_THREADS"] = "8"
        client = ka.Client(boss=None)
        client.service.replies.append(types.SimpleNamespace(request_id=9, payload=None))
        client.poll()
        self.assertEqual(os.environ["RAYON_NUM_THREADS"], "8")

    def install(self, boss):
        mods = {"kitty": types.ModuleType("kitty"),
                "kitty.boss": types.SimpleNamespace(get_boss=lambda: boss),
                "kitty.window": types.SimpleNamespace(path_from_osc7_url=str),
                "kitty.fast_data_types": types.SimpleNamespace(
                    add_timer=lambda *a: 1, remove_timer=lambda _t: None)}
        with mock.patch.dict(sys.modules, mods):
            return ka.install()

    def test_reload_keeps_the_connection_unless_its_settings_changed(self):
        boss = types.SimpleNamespace(window_id_map={})
        first = self.install(boss)
        self.assertIs(self.install(boss).service, first.service)
        del boss.kitty_worker.spec  # a client from before spec was recorded
        old = boss.kitty_worker.service
        self.assertIsNot(self.install(boss).service, old)
        self.assertTrue(old.closed)


if __name__ == "__main__":
    unittest.main()
