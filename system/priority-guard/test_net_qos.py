"""Unit tests for net_qos.py: analog congestion controller + colocation/Internet immunity."""

from __future__ import annotations

import ipaddress
import json
import socket
import unittest

import net_qos


def home_uplink() -> net_qos.UplinkInfo:
    return net_qos.UplinkInfo(
        dev="eno1",
        gateway_ip="192.168.1.1",
        gateway_mac="74:24:9f:c4:06:6d",
        ipv4_addr="192.168.1.208",
        ipv4_network=ipaddress.IPv4Network("192.168.1.0/24"),
        lan_v4_cidrs=("192.168.1.0/24", "224.0.0.0/4", "255.255.255.255/32", "169.254.0.0/16"),
        lan_v6_cidrs=("fe80::/10", "fc00::/7", "ff00::/8", "2605:59c0:21ed:5d08::/64"),
    )


def public_uplink() -> net_qos.UplinkInfo:
    return net_qos.UplinkInfo(
        dev="eno1",
        gateway_ip="203.0.113.1",
        gateway_mac="00:1b:21:aa:bb:cc",
        ipv4_addr="203.0.113.208",
        ipv4_network=ipaddress.IPv4Network("203.0.113.0/24"),
        lan_v4_cidrs=("203.0.113.0/24",),
        lan_v6_cidrs=("fe80::/10",),
    )


class TestColocationAndInternetSafety(unittest.TestCase):
    def test_beacon_targets_never_contain_public_internet_ips(self) -> None:
        targets = net_qos.compute_beacon_targets(home_uplink())
        self.assertEqual(targets, [("multicast", "239.255.77.88"), ("broadcast", "192.168.1.255")])
        for mode, dest in targets:
            addr = ipaddress.IPv4Address(dest)
            if mode == "multicast":
                # 239.255.0.0/16 is RFC 2365 IPv4 Local Scope multicast (never Internet-routed).
                self.assertTrue(addr.is_multicast)
                self.assertIn(addr, ipaddress.IPv4Network("239.255.0.0/16"))
            else:
                self.assertTrue(net_qos.is_rfc1918(addr), f"broadcast {dest} must be RFC1918")
                self.assertFalse(addr.is_global, f"broadcast {dest} must never be globally routable")

    def test_refuses_beacons_on_public_internet_uplink(self) -> None:
        self.assertFalse(net_qos.uplink_is_private_lan(public_uplink()))
        self.assertEqual(net_qos.compute_beacon_targets(public_uplink()), [])
        self.assertEqual(net_qos.compute_beacon_targets(None), [])

    def test_refuses_socket_on_non_rfc1918_ip(self) -> None:
        for ip in ("203.0.113.208", "100.64.0.5", "8.8.8.8", "127.0.0.1"):
            with self.assertRaises(ValueError):
                net_qos.create_lan_beacon_socket("multicast", ip)

    def test_socket_enforces_ttl_1_so_routers_drop_before_internet(self) -> None:
        # In the Nix build sandbox only loopback exists, so intercept IP_MULTICAST_IF
        # and bind() while letting the real kernel enforce IP_TTL/IP_MULTICAST_TTL/SO_BROADCAST.
        real_bind = socket.socket.bind
        real_setsockopt = socket.socket.setsockopt
        bound: list[object] = []
        mcast_ifs: list[object] = []

        def fake_bind(self_sock: socket.socket, addr: object) -> None:
            bound.append(addr)

        def fake_setsockopt(self_sock: socket.socket, level: int, optname: int, value: object) -> None:
            if level == socket.IPPROTO_IP and optname == socket.IP_MULTICAST_IF:
                mcast_ifs.append(value)
                return
            real_setsockopt(self_sock, level, optname, value)  # type: ignore[arg-type]

        socket.socket.bind = fake_bind  # type: ignore[method-assign]
        socket.socket.setsockopt = fake_setsockopt  # type: ignore[method-assign]
        try:
            sock = net_qos.create_lan_beacon_socket("broadcast", "192.168.1.208")
            try:
                self.assertEqual(sock.getsockopt(socket.IPPROTO_IP, socket.IP_TTL), 1)
                self.assertEqual(sock.getsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL), 1)
                self.assertEqual(sock.getsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST), 1)
                self.assertEqual(mcast_ifs, [socket.inet_aton("192.168.1.208")])
                self.assertEqual(bound, [("192.168.1.208", 0)])
            finally:
                sock.close()
        finally:
            socket.socket.bind = real_bind  # type: ignore[method-assign]
            socket.socket.setsockopt = real_setsockopt  # type: ignore[method-assign]

    def test_beacon_payload_carries_gateway_identity(self) -> None:
        raw = net_qos.build_beacon_payload("active", home_uplink(), 1800, 14000, 0.72, sender="nixos")
        msg = json.loads(raw.decode("utf-8"))
        self.assertEqual(msg["v"], 1)
        self.assertEqual(msg["type"], "zoom_qos")
        self.assertEqual(msg["gateway"], "192.168.1.1")
        self.assertEqual(msg["gateway_mac"], "74:24:9f:c4:06:6d")
        self.assertEqual(msg["throttle"], 0.72)


class TestAnalogCongestionController(unittest.TestCase):
    def test_logarithmic_mapping_is_monotonic_and_bounded(self) -> None:
        up0, down0 = net_qos.throttle_to_rates(0.0)
        up5, down5 = net_qos.throttle_to_rates(0.5)
        up1, down1 = net_qos.throttle_to_rates(1.0)
        self.assertEqual((up0, down0), (net_qos.MAX_UP_KBIT, net_qos.MAX_DOWN_KBIT))
        self.assertEqual((up1, down1), (net_qos.MIN_UP_KBIT, net_qos.MIN_DOWN_KBIT))
        self.assertTrue(up1 < up5 < up0)
        self.assertTrue(down1 < down5 < down0)

    def test_analog_throttles_down_on_bufferbloat_and_recovers_when_clean(self) -> None:
        ctrl = net_qos.AnalogThrottleController(initial_throttle=0.2)
        # Establish clean 25 ms baseline.
        s0 = ctrl.update(rtt_ms=25.0)
        self.assertAlmostEqual(s0.baseline_rtt_ms or 0.0, 25.0, places=1)
        t_clean = s0.throttle

        # Mild bufferbloat (+35 ms -> 60 ms) should smoothly nudge throttle up.
        s1 = ctrl.update(rtt_ms=60.0, local_tx_kbit=2500.0)
        self.assertGreater(s1.throttle, t_clean)
        self.assertLess(s1.up_kbit, s0.up_kbit)
        self.assertLess(s1.throttle, 1.0)

        # Severe bufferbloat (+120 ms -> 145 ms) should step down harder.
        s2 = ctrl.update(rtt_ms=145.0, local_tx_kbit=4000.0)
        self.assertGreater(s2.throttle - s1.throttle, s1.throttle - t_clean)
        self.assertLess(s2.up_kbit, s1.up_kbit)

        # Sustained packet loss pushes smoothly to the floor without going below MIN.
        for _ in range(10):
            s_loss = ctrl.update(rtt_ms=None, lost_all=True)
        self.assertEqual(s_loss.throttle, 1.0)
        self.assertEqual(s_loss.up_kbit, net_qos.MIN_UP_KBIT)
        self.assertEqual(s_loss.down_kbit, net_qos.MIN_DOWN_KBIT)

        # Once the WAN clears (25 ms again), throttle smoothly relaxes back toward 0.
        prev = s_loss.throttle
        for _ in range(5):
            s_rec = ctrl.update(rtt_ms=25.0)
            self.assertLess(s_rec.throttle, prev)
            prev = s_rec.throttle
        self.assertGreater(s_rec.up_kbit, net_qos.MIN_UP_KBIT)

    def test_deadband_holds_steady_without_oscillation(self) -> None:
        ctrl = net_qos.AnalogThrottleController(initial_throttle=0.5)
        ctrl.update(rtt_ms=25.0)
        before = ctrl.throttle
        # 15 ms above baseline sits inside [12, 20) deadband -> no jitter.
        after = ctrl.update(rtt_ms=40.0).throttle
        self.assertEqual(after, before)


class TestLocalZoomPriorityLane(unittest.TestCase):
    def test_local_tc_commands_prioritize_zoom_and_bypass_lan(self) -> None:
        up = home_uplink()
        cmds = net_qos.build_local_apply_commands(up.dev, "ifb-qos0", 2000, 18000, up.lan_v4_cidrs, up.lan_v6_cidrs)
        joined = [" ".join(c) for c in cmds]
        self.assertTrue(any("classid 1:15 htb rate 20mbit ceil 1000mbit quantum 1514 prio 1" in s for s in joined))
        self.assertTrue(any("handle 0x10/0x10 fw flowid 1:15" in s and "dev eno1" in s for s in joined))
        self.assertTrue(any("handle 0x10/0x10 fw flowid 1:15" in s and "dev ifb-qos0" in s for s in joined))
        self.assertTrue(any("action connmark pipe action mirred egress redirect dev ifb-qos0" in s for s in joined))
        self.assertTrue(any("dev eno1 parent 1:1 classid 1:20 htb rate 2000kbit ceil 2000kbit" in s for s in joined))


if __name__ == "__main__":
    unittest.main(verbosity=2)
