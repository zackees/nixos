"""kitty_async's connection: cheap health probes, and no leaked RAYON limit."""
import os
import sys
import types
import unittest
from typing import cast
from unittest import mock

_rps = sys.modules.setdefault("running_process_service", types.ModuleType("running_process_service"))
_rps.ServiceSpec = lambda **kw: kw  # pyright: ignore[reportAttributeAccessIssue]  # test stand-in for the native wheel
_rps.serve = lambda *a, **kw: None  # pyright: ignore[reportAttributeAccessIssue]  # test stand-in for the native wheel
_rps.ServiceUnavailable = type("ServiceUnavailable", (RuntimeError,), {})  # pyright: ignore[reportAttributeAccessIssue]  # test stand-in for the native wheel
_rps.QueueFull = type("QueueFull", (RuntimeError,), {})  # pyright: ignore[reportAttributeAccessIssue]  # test stand-in for the native wheel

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


class FakeBoss:
    """The slice of kitty's Boss that install() touches."""
    def __init__(self) -> None:
        self.window_id_map: dict[int, object] = {}
        self.kitty_worker: ka.Client | None = None


class ConnectTest(unittest.TestCase):
    seen: list[str | None] = []

    def setUp(self):
        self.seen = []

        def connect(_spec, queue_depth):
            self.seen.append(os.environ.get("RAYON_NUM_THREADS"))
            return FakeService()

        _rps.ServiceClient = types.SimpleNamespace(connect=connect)  # pyright: ignore[reportAttributeAccessIssue]  # test stand-in for the native wheel
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("RAYON_NUM_THREADS", None)
        ka._rayon_capped = False

    def fake(self, client: ka.Client) -> FakeService:
        service = client.service
        assert isinstance(service, FakeService)
        return service

    def test_probe_is_rare(self):
        spec = cast(dict[str, float], cast(object, ka.SPEC))  # the stand-in builds SPEC as a plain dict
        self.assertGreaterEqual(spec["health_interval"], 30)

    def test_rayon_is_capped_until_the_first_reply(self):
        client = ka.Client(boss=None)
        self.assertEqual(self.seen, ["1"])
        client.poll()
        self.assertEqual(os.environ.get("RAYON_NUM_THREADS"), "1")
        self.fake(client).replies.append(types.SimpleNamespace(request_id=9, payload=None))
        client.poll()
        self.assertNotIn("RAYON_NUM_THREADS", os.environ)

    def test_the_users_own_value_survives(self):
        os.environ["RAYON_NUM_THREADS"] = "8"
        client = ka.Client(boss=None)
        self.fake(client).replies.append(types.SimpleNamespace(request_id=9, payload=None))
        client.poll()
        self.assertEqual(os.environ["RAYON_NUM_THREADS"], "8")

    def install(self, boss):
        mods = {"kitty": types.ModuleType("kitty"),
                "kitty.boss": types.SimpleNamespace(get_boss=lambda: boss),
                "kitty.window": types.SimpleNamespace(path_from_osc7_url=str),
                "kitty.fast_data_types": types.SimpleNamespace(
                    add_timer=lambda *a: 1, remove_timer=lambda _t: None)}
        with mock.patch.dict(sys.modules, mods):
            client = ka.install()
        assert client is not None
        return client

    def test_reload_keeps_the_connection_unless_its_settings_changed(self):
        boss = FakeBoss()
        first = self.install(boss)
        self.assertIs(self.install(boss).service, first.service)
        current = boss.kitty_worker
        assert current is not None
        del current.spec  # a client from before spec was recorded
        old = self.fake(current)
        self.assertIsNot(self.install(boss).service, old)
        self.assertTrue(old.closed)


if __name__ == "__main__":
    unittest.main()
