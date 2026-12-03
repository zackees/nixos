# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Zoom priority lane + dynamic analog LAN QoS controller for nixos.

While a Zoom meeting is active on this workstation:
  1. Gives Zoom a prioritized, unthrottled lane on eno1 (both upload via
     mangle cgroup/port MARK+CONNMARK+DSCP EF, and download via ingress
     act_connmark -> IFB).
  2. Runs a closed-loop analog congestion controller driven by live internet
     RTT inflation (delta over baseline across multiple reflectors) and local
     bandwidth usage, continuously adjusting a smooth analog throttle value in
     [0.0, 1.0] (mapped logarithmically to up/down kbit/s).
  3. Applies that analog cap in-place via ``tc class change`` to all non-Zoom,
     non-LAN WAN traffic on this desktop.
  4. Broadcasts TTL=1 private-LAN-only UDP beacons (multicast 239.255.77.88 +
     local RFC1918 subnet broadcast) carrying our live gateway IP + ARP MAC so
     any Dell runner host sharing the exact same L2 network and router smoothly
     tracks the analog cap. Co-located runners on the Internet or behind any
     other router never receive TTL=1 beacons and never match gateway_mac.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BEACON_PORT = 47831
MULTICAST_GROUP = "239.255.77.88"
IFB_DEV = "ifb-qos0"
MANGLE_CHAIN = "ZOOM-QOS-OUT"
ZOOM_MARK = "0x10"
STATUS_FILE = "/run/desktop-priority-guard/net-qos.json"

REFLECTORS = ("1.1.1.1", "8.8.8.8", "9.9.9.9")

MIN_UP_KBIT = 600
MAX_UP_KBIT = 50_000
MIN_DOWN_KBIT = 3_000
MAX_DOWN_KBIT = 300_000
INITIAL_THROTTLE = 0.55
BEACON_TTL_S = 45.0
BEACON_INTERVAL_S = 5.0
LINK_RATE_MBIT = 1000

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
RTT_RE = re.compile(r"time=([0-9]+(?:\.[0-9]+)?)\s*ms")
RFC1918_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
ALWAYS_LAN_V4 = ("224.0.0.0/4", "255.255.255.255/32", "169.254.0.0/16")
ALWAYS_LAN_V6 = ("fe80::/10", "fc00::/7", "ff00::/8")


@dataclass(frozen=True)
class UplinkInfo:
    dev: str
    gateway_ip: str
    gateway_mac: str
    ipv4_addr: str
    ipv4_network: ipaddress.IPv4Network
    lan_v4_cidrs: tuple[str, ...]
    lan_v6_cidrs: tuple[str, ...]


@dataclass(frozen=True)
class AnalogStep:
    throttle: float
    up_kbit: int
    down_kbit: int
    rtt_ms: float | None
    baseline_rtt_ms: float | None
    delta_rtt_ms: float | None
    local_tx_kbit: float
    local_rx_kbit: float


def is_rfc1918(ip: str | ipaddress.IPv4Address) -> bool:
    """True strictly for RFC1918 private LAN IPv4 addresses."""
    try:
        addr = ip if isinstance(ip, ipaddress.IPv4Address) else ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    return any(addr in net for net in RFC1918_NETWORKS)


def uplink_is_private_lan(uplink: UplinkInfo | None) -> bool:
    """True only when both gateway and uplink address are RFC1918 private LAN addresses."""
    if uplink is None:
        return False
    return is_rfc1918(uplink.gateway_ip) and is_rfc1918(uplink.ipv4_addr)


def normalize_mac(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    mac = raw.strip().lower()
    return mac if MAC_RE.match(mac) else None


def throttle_to_rates(
    throttle: float,
    min_up_kbit: int = MIN_UP_KBIT,
    max_up_kbit: int = MAX_UP_KBIT,
    min_down_kbit: int = MIN_DOWN_KBIT,
    max_down_kbit: int = MAX_DOWN_KBIT,
) -> tuple[int, int]:
    """Map analog throttle in [0.0, 1.0] logarithmically to (up_kbit, down_kbit)."""
    t = max(0.0, min(1.0, float(throttle)))
    up = int(round(max_up_kbit * math.pow(min_up_kbit / max_up_kbit, t)))
    down = int(round(max_down_kbit * math.pow(min_down_kbit / max_down_kbit, t)))
    return max(min_up_kbit, min(max_up_kbit, up)), max(min_down_kbit, min(max_down_kbit, down))


class AnalogThrottleController:
    """Closed-loop analog congestion controller (delay + bandwidth pressure).

    Adjusts a continuous throttle value in [0.0, 1.0] on every tick:
      - 0.0 -> maximum headroom (network unsaturated)
      - 1.0 -> floor rate (heavy saturation / packet loss)

    Uses minimum RTT across multiple internet reflectors relative to a slow
    baseline EWMA, plus local TX/RX bandwidth activity so rising delay under
    active load smoothly dials bandwidth down before Zoom drops frames, and
    smoothly opens bandwidth back up once the link clears.
    """

    def __init__(
        self,
        initial_throttle: float = INITIAL_THROTTLE,
        min_up_kbit: int = MIN_UP_KBIT,
        max_up_kbit: int = MAX_UP_KBIT,
        min_down_kbit: int = MIN_DOWN_KBIT,
        max_down_kbit: int = MAX_DOWN_KBIT,
    ) -> None:
        self.initial_throttle = max(0.0, min(1.0, initial_throttle))
        self.min_up_kbit = min_up_kbit
        self.max_up_kbit = max_up_kbit
        self.min_down_kbit = min_down_kbit
        self.max_down_kbit = max_down_kbit
        self.throttle = self.initial_throttle
        self.baseline_rtt_ms: float | None = None

    def reset(self) -> None:
        self.throttle = self.initial_throttle
        self.baseline_rtt_ms = None

    def rates(self) -> tuple[int, int]:
        return throttle_to_rates(
            self.throttle,
            self.min_up_kbit,
            self.max_up_kbit,
            self.min_down_kbit,
            self.max_down_kbit,
        )

    def update(
        self,
        rtt_ms: float | None,
        lost_all: bool = False,
        local_tx_kbit: float = 0.0,
        local_rx_kbit: float = 0.0,
    ) -> AnalogStep:
        """Advance the analog throttle state by one control sample."""
        delta_rtt: float | None = None
        if lost_all or rtt_ms is None:
            # All reflectors timed out: assume severe uplink/downlink saturation.
            self.throttle = min(1.0, self.throttle + 0.22)
        else:
            if self.baseline_rtt_ms is None:
                self.baseline_rtt_ms = rtt_ms
            else:
                # Track downward shifts quickly (satellite handoff / cleaner path),
                # and upward shifts very slowly so bufferbloat doesn't mask itself.
                alpha = 0.25 if rtt_ms < self.baseline_rtt_ms else 0.01
                self.baseline_rtt_ms = (1.0 - alpha) * self.baseline_rtt_ms + alpha * rtt_ms

            delta_rtt = max(0.0, rtt_ms - self.baseline_rtt_ms)
            # Active bandwidth pressure: if we are pushing >1.5 Mbps up or >15 Mbps down,
            # lower the latency trigger slightly so we damp saturation earlier.
            bw_active = local_tx_kbit >= 1500.0 or local_rx_kbit >= 15000.0
            low_thresh = 10.0 if bw_active else 12.0
            high_thresh = 18.0 if bw_active else 20.0

            if delta_rtt >= 80.0:
                step = min(0.28, 0.14 + (delta_rtt - 80.0) / 400.0)
                self.throttle = min(1.0, self.throttle + step)
            elif delta_rtt >= high_thresh:
                pressure = (delta_rtt - high_thresh) / (80.0 - high_thresh)
                step = 0.03 + 0.11 * pressure
                self.throttle = min(1.0, self.throttle + step)
            elif delta_rtt < low_thresh:
                # Smoothly release throttle when the shared WAN is clean.
                release = 0.025 if delta_rtt < 6.0 else 0.015
                self.throttle = max(0.0, self.throttle - release)
            # Between low_thresh and high_thresh: equilibrium deadband (hold steady).

        up_kbit, down_kbit = self.rates()
        return AnalogStep(
            throttle=self.throttle,
            up_kbit=up_kbit,
            down_kbit=down_kbit,
            rtt_ms=rtt_ms,
            baseline_rtt_ms=self.baseline_rtt_ms,
            delta_rtt_ms=delta_rtt,
            local_tx_kbit=local_tx_kbit,
            local_rx_kbit=local_rx_kbit,
        )


def compute_beacon_targets(uplink: UplinkInfo | None) -> list[tuple[str, str]]:
    """Return strictly local-L2-only (mode, dest_ip) beacon targets.

    Returns [] if the host is not on an RFC1918 private LAN. Never returns any
    public Internet IP or routed destination.
    """
    if not uplink_is_private_lan(uplink) or uplink is None:
        return []
    targets: list[tuple[str, str]] = [("multicast", MULTICAST_GROUP)]
    bcast = str(uplink.ipv4_network.broadcast_address)
    if is_rfc1918(bcast):
        targets.append(("broadcast", bcast))
    return targets


def build_beacon_payload(
    state: str,
    uplink: UplinkInfo,
    up_kbit: int,
    down_kbit: int,
    throttle: float,
    ttl_s: float = BEACON_TTL_S,
    sender: str | None = None,
) -> bytes:
    payload = {
        "v": 1,
        "type": "zoom_qos",
        "state": state,
        "sender": sender or socket.gethostname(),
        "gateway": uplink.gateway_ip,
        "gateway_mac": uplink.gateway_mac,
        "ttl_s": round(ttl_s, 1),
        "up_kbit": int(up_kbit),
        "down_kbit": int(down_kbit),
        "throttle": round(max(0.0, min(1.0, throttle)), 3),
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def create_lan_beacon_socket(mode: str, local_ip: str) -> socket.socket:
    """Create a UDP socket strictly pinned to TTL=1 on the local RFC1918 interface."""
    if not is_rfc1918(local_ip):
        raise ValueError(f"refusing to create LAN beacon socket on non-RFC1918 IP: {local_ip}")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        # Enforce IP_TTL=1 and IP_MULTICAST_TTL=1 so L3 routers drop packets at hop 1.
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local_ip))
        if mode == "broadcast":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind((local_ip, 0))
    except Exception:
        sock.close()
        raise
    return sock


def send_lan_beacon(
    uplink: UplinkInfo | None,
    state: str,
    up_kbit: int,
    down_kbit: int,
    throttle: float,
    port: int = BEACON_PORT,
) -> list[str]:
    """Send TTL=1 Zoom QoS beacon strictly to local-LAN multicast + subnet broadcast."""
    targets = compute_beacon_targets(uplink)
    if not targets or uplink is None:
        return []
    payload = build_beacon_payload(state, uplink, up_kbit, down_kbit, throttle)
    sent: list[str] = []
    for mode, dest_ip in targets:
        sock: socket.socket | None = None
        try:
            sock = create_lan_beacon_socket(mode, uplink.ipv4_addr)
            sock.sendto(payload, (dest_ip, port))
            sent.append(f"{mode}:{dest_ip}:{port}")
        except OSError as exc:
            print(f"net-qos: beacon {mode} -> {dest_ip}:{port} failed: {exc}", file=sys.stderr, flush=True)
        finally:
            if sock is not None:
                sock.close()
    return sent


def run_json_cmd(cmd: list[str]) -> Any:
    res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=5)
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return []


def discover_uplink() -> UplinkInfo | None:
    routes = run_json_cmd(["ip", "-j", "-4", "route", "show", "default"])
    if not isinstance(routes, list) or not routes:
        return None
    dev: str | None = None
    gateway_ip: str | None = None
    for route in routes:
        if isinstance(route, dict) and route.get("dev") and route.get("gateway"):
            dev = str(route["dev"])
            gateway_ip = str(route["gateway"])
            break
    if not dev or not gateway_ip or dev.startswith(("docker", "br-", "veth", "lo", "ifb")):
        return None

    neighs = run_json_cmd(["ip", "-j", "-4", "neigh", "show", "to", gateway_ip, "dev", dev])
    gateway_mac: str | None = None
    if isinstance(neighs, list):
        for entry in neighs:
            if isinstance(entry, dict):
                gateway_mac = normalize_mac(entry.get("lladdr"))
                if gateway_mac:
                    break
    if not gateway_mac:
        return None

    addrs_v4 = run_json_cmd(["ip", "-j", "-4", "addr", "show", "dev", dev])
    ipv4_addr: str | None = None
    ipv4_net: ipaddress.IPv4Network | None = None
    lan_v4: list[str] = []
    if isinstance(addrs_v4, list):
        for iface in addrs_v4:
            for info in iface.get("addr_info", []):
                if info.get("family") != "inet" or not info.get("local"):
                    continue
                local = str(info["local"])
                prefixlen = int(info.get("prefixlen", 32))
                net = ipaddress.IPv4Interface(f"{local}/{prefixlen}").network
                if ipv4_addr is None:
                    ipv4_addr = local
                    ipv4_net = net
                if str(net) not in lan_v4:
                    lan_v4.append(str(net))
    if not ipv4_addr or ipv4_net is None:
        return None
    for extra in ALWAYS_LAN_V4:
        if extra not in lan_v4:
            lan_v4.append(extra)

    addrs_v6 = run_json_cmd(["ip", "-j", "-6", "addr", "show", "dev", dev])
    lan_v6: list[str] = list(ALWAYS_LAN_V6)
    if isinstance(addrs_v6, list):
        for iface in addrs_v6:
            for info in iface.get("addr_info", []):
                if info.get("family") != "inet6" or not info.get("local"):
                    continue
                local = str(info["local"])
                prefixlen = int(info.get("prefixlen", 128))
                net6 = str(ipaddress.IPv6Interface(f"{local}/{prefixlen}").network)
                if net6 not in lan_v6:
                    lan_v6.append(net6)

    return UplinkInfo(
        dev=dev,
        gateway_ip=gateway_ip,
        gateway_mac=gateway_mac,
        ipv4_addr=ipv4_addr,
        ipv4_network=ipv4_net,
        lan_v4_cidrs=tuple(lan_v4),
        lan_v6_cidrs=tuple(lan_v6),
    )


def _ping_one(host: str) -> float | None:
    try:
        res = subprocess.run(
            ["ping", "-n", "-c", "1", "-W", "1", host],
            capture_output=True,
            text=True,
            check=False,
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    m = RTT_RE.search(res.stdout)
    return float(m.group(1)) if m else None


def probe_wan_rtt_ms(reflectors: tuple[str, ...] = REFLECTORS) -> tuple[float | None, bool]:
    """Ping multiple internet reflectors in parallel; return (min_rtt_ms, lost_all)."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(reflectors)) as pool:
        results = [r for r in pool.map(_ping_one, reflectors) if r is not None]
    if not results:
        return None, True
    return min(results), False


def read_nic_bytes(dev: str) -> tuple[int, int] | None:
    try:
        rx = int(Path(f"/sys/class/net/{dev}/statistics/rx_bytes").read_text().strip())
        tx = int(Path(f"/sys/class/net/{dev}/statistics/tx_bytes").read_text().strip())
        return rx, tx
    except (OSError, ValueError):
        return None


def find_zoom_cgroups(uid: int) -> tuple[str, ...]:
    """Return existing cgroup2 relative paths (no leading slash) dedicated to Zoom."""
    app_rel = f"user.slice/user-{uid}.slice/user@{uid}.service/app.slice"
    app_dir = Path("/sys/fs/cgroup") / app_rel
    paths: list[str] = []
    try:
        for entry in sorted(app_dir.iterdir()):
            if "zoom" in entry.name.lower() and entry.is_dir():
                paths.append(f"{app_rel}/{entry.name}")
    except OSError:
        pass
    return tuple(paths)


def build_mangle_rules(zoom_cgroups: tuple[str, ...]) -> list[list[str]]:
    """Build iptables/ip6tables rules for Zoom priority marking + CONNMARK + DSCP EF."""
    rules: list[list[str]] = []
    for cg in zoom_cgroups:
        rules.append(["-m", "cgroup", "--path", cg, "-j", "MARK", "--set-xmark", f"{ZOOM_MARK}/{ZOOM_MARK}"])
        rules.append(["-m", "cgroup", "--path", cg, "-j", "CONNMARK", "--set-xmark", f"{ZOOM_MARK}/{ZOOM_MARK}"])
        rules.append(["-m", "cgroup", "--path", cg, "-j", "DSCP", "--set-dscp-class", "EF"])
    # Fallback media ports if a Zoom child ever runs outside a Zoom cgroup.
    for proto, ports in (("udp", "8801:8810"), ("tcp", "8801:8810"), ("udp", "3478:3479")):
        rules.append(["-p", proto, "--dport", ports, "-j", "MARK", "--set-xmark", f"{ZOOM_MARK}/{ZOOM_MARK}"])
        rules.append(["-p", proto, "--dport", ports, "-j", "CONNMARK", "--set-xmark", f"{ZOOM_MARK}/{ZOOM_MARK}"])
        rules.append(["-p", proto, "--dport", ports, "-j", "DSCP", "--set-dscp-class", "EF"])
    return rules


def clear_mangle_rules() -> None:
    for tool in ("iptables", "ip6tables"):
        subprocess.run([tool, "-w", "-t", "mangle", "-D", "POSTROUTING", "-j", MANGLE_CHAIN], capture_output=True, check=False)
        subprocess.run([tool, "-w", "-t", "mangle", "-F", MANGLE_CHAIN], capture_output=True, check=False)
        subprocess.run([tool, "-w", "-t", "mangle", "-X", MANGLE_CHAIN], capture_output=True, check=False)


def apply_mangle_rules(zoom_cgroups: tuple[str, ...]) -> None:
    clear_mangle_rules()
    rules = build_mangle_rules(zoom_cgroups)
    for tool in ("iptables", "ip6tables"):
        subprocess.run([tool, "-w", "-t", "mangle", "-N", MANGLE_CHAIN], capture_output=True, check=False)
        for rule in rules:
            subprocess.run([tool, "-w", "-t", "mangle", "-A", MANGLE_CHAIN, *rule], capture_output=True, check=False)
        subprocess.run([tool, "-w", "-t", "mangle", "-I", "POSTROUTING", "1", "-j", MANGLE_CHAIN], capture_output=True, check=False)


def build_local_apply_commands(
    dev: str,
    ifb_dev: str,
    up_kbit: int,
    down_kbit: int,
    lan_v4_cidrs: tuple[str, ...],
    lan_v6_cidrs: tuple[str, ...],
) -> list[list[str]]:
    """Build tc commands on nixos: 1:10 LAN (1G), 1:15 Zoom priority lane, 1:20 bulk WAN."""
    cmds: list[list[str]] = [
        ["tc", "qdisc", "replace", "dev", dev, "root", "handle", "1:", "htb", "default", "20", "r2q", "10"],
        ["tc", "class", "replace", "dev", dev, "parent", "1:", "classid", "1:1", "htb", "rate", f"{LINK_RATE_MBIT}mbit", "ceil", f"{LINK_RATE_MBIT}mbit"],
        ["tc", "class", "replace", "dev", dev, "parent", "1:1", "classid", "1:10", "htb", "rate", f"{LINK_RATE_MBIT}mbit", "ceil", f"{LINK_RATE_MBIT}mbit", "quantum", "15140", "prio", "0"],
        ["tc", "class", "replace", "dev", dev, "parent", "1:1", "classid", "1:15", "htb", "rate", "20mbit", "ceil", f"{LINK_RATE_MBIT}mbit", "quantum", "1514", "prio", "1"],
        ["tc", "class", "replace", "dev", dev, "parent", "1:1", "classid", "1:20", "htb", "rate", f"{up_kbit}kbit", "ceil", f"{up_kbit}kbit", "quantum", "1514", "prio", "2"],
        ["tc", "qdisc", "replace", "dev", dev, "parent", "1:10", "handle", "10:", "fq_codel"],
        ["tc", "qdisc", "replace", "dev", dev, "parent", "1:15", "handle", "15:", "fq_codel"],
        ["tc", "qdisc", "replace", "dev", dev, "parent", "1:20", "handle", "20:", "fq_codel"],
        ["tc", "filter", "add", "dev", dev, "parent", "1:", "pref", "5", "protocol", "arp", "matchall", "flowid", "1:10"],
        # Zoom priority lane (marked by mangle ZOOM-QOS-OUT) + DNS + ICMP/ICMPv6.
        ["tc", "filter", "add", "dev", dev, "parent", "1:", "pref", "20", "protocol", "ip", "handle", f"{ZOOM_MARK}/{ZOOM_MARK}", "fw", "flowid", "1:15"],
        ["tc", "filter", "add", "dev", dev, "parent", "1:", "pref", "21", "protocol", "ipv6", "handle", f"{ZOOM_MARK}/{ZOOM_MARK}", "fw", "flowid", "1:15"],
        ["tc", "filter", "add", "dev", dev, "parent", "1:", "pref", "22", "protocol", "ip", "flower", "ip_proto", "icmp", "flowid", "1:15"],
        ["tc", "filter", "add", "dev", dev, "parent", "1:", "pref", "23", "protocol", "ipv6", "flower", "ip_proto", "icmpv6", "flowid", "1:15"],
        ["tc", "filter", "add", "dev", dev, "parent", "1:", "pref", "24", "protocol", "ip", "flower", "ip_proto", "udp", "dst_port", "53", "flowid", "1:15"],
    ]
    for cidr in lan_v4_cidrs:
        cmds.append(["tc", "filter", "add", "dev", dev, "parent", "1:", "pref", "10", "protocol", "ip", "flower", "dst_ip", cidr, "flowid", "1:10"])
    for cidr in lan_v6_cidrs:
        cmds.append(["tc", "filter", "add", "dev", dev, "parent", "1:", "pref", "11", "protocol", "ipv6", "flower", "dst_ip", cidr, "flowid", "1:10"])

    # Ingress via IFB with act_connmark restoring Zoom's 0x10 mark onto return flows!
    cmds.extend([
        ["ip", "link", "set", "dev", ifb_dev, "up"],
        ["tc", "qdisc", "replace", "dev", ifb_dev, "root", "handle", "1:", "htb", "default", "20", "r2q", "10"],
        ["tc", "class", "replace", "dev", ifb_dev, "parent", "1:", "classid", "1:1", "htb", "rate", f"{LINK_RATE_MBIT}mbit", "ceil", f"{LINK_RATE_MBIT}mbit"],
        ["tc", "class", "replace", "dev", ifb_dev, "parent", "1:1", "classid", "1:10", "htb", "rate", f"{LINK_RATE_MBIT}mbit", "ceil", f"{LINK_RATE_MBIT}mbit", "quantum", "15140", "prio", "0"],
        ["tc", "class", "replace", "dev", ifb_dev, "parent", "1:1", "classid", "1:15", "htb", "rate", "40mbit", "ceil", f"{LINK_RATE_MBIT}mbit", "quantum", "1514", "prio", "1"],
        ["tc", "class", "replace", "dev", ifb_dev, "parent", "1:1", "classid", "1:20", "htb", "rate", f"{down_kbit}kbit", "ceil", f"{down_kbit}kbit", "quantum", "1514", "prio", "2"],
        ["tc", "qdisc", "replace", "dev", ifb_dev, "parent", "1:10", "handle", "10:", "fq_codel"],
        ["tc", "qdisc", "replace", "dev", ifb_dev, "parent", "1:15", "handle", "15:", "fq_codel"],
        ["tc", "qdisc", "replace", "dev", ifb_dev, "parent", "1:20", "handle", "20:", "fq_codel"],
        ["tc", "filter", "add", "dev", ifb_dev, "parent", "1:", "pref", "5", "protocol", "arp", "matchall", "flowid", "1:10"],
        ["tc", "filter", "add", "dev", ifb_dev, "parent", "1:", "pref", "20", "protocol", "ip", "handle", f"{ZOOM_MARK}/{ZOOM_MARK}", "fw", "flowid", "1:15"],
        ["tc", "filter", "add", "dev", ifb_dev, "parent", "1:", "pref", "21", "protocol", "ipv6", "handle", f"{ZOOM_MARK}/{ZOOM_MARK}", "fw", "flowid", "1:15"],
        ["tc", "filter", "add", "dev", ifb_dev, "parent", "1:", "pref", "22", "protocol", "ip", "flower", "ip_proto", "icmp", "flowid", "1:15"],
        ["tc", "filter", "add", "dev", ifb_dev, "parent", "1:", "pref", "23", "protocol", "ipv6", "flower", "ip_proto", "icmpv6", "flowid", "1:15"],
        ["tc", "filter", "add", "dev", ifb_dev, "parent", "1:", "pref", "24", "protocol", "ip", "flower", "ip_proto", "udp", "src_port", "53", "flowid", "1:15"],
    ])
    for cidr in lan_v4_cidrs:
        cmds.append(["tc", "filter", "add", "dev", ifb_dev, "parent", "1:", "pref", "10", "protocol", "ip", "flower", "src_ip", cidr, "flowid", "1:10"])
    for cidr in lan_v6_cidrs:
        cmds.append(["tc", "filter", "add", "dev", ifb_dev, "parent", "1:", "pref", "11", "protocol", "ipv6", "flower", "src_ip", cidr, "flowid", "1:10"])

    cmds.extend([
        ["tc", "qdisc", "add", "dev", dev, "handle", "ffff:", "ingress"],
        [
            "tc", "filter", "add", "dev", dev, "parent", "ffff:", "pref", "10",
            "protocol", "all", "matchall",
            "action", "connmark", "pipe",
            "action", "mirred", "egress", "redirect", "dev", ifb_dev,
        ],
    ])
    return cmds


def build_local_rate_update_commands(dev: str, ifb_dev: str, up_kbit: int, down_kbit: int) -> list[list[str]]:
    return [
        ["tc", "class", "change", "dev", dev, "parent", "1:1", "classid", "1:20", "htb", "rate", f"{up_kbit}kbit", "ceil", f"{up_kbit}kbit", "quantum", "1514", "prio", "2"],
        ["tc", "class", "change", "dev", ifb_dev, "parent", "1:1", "classid", "1:20", "htb", "rate", f"{down_kbit}kbit", "ceil", f"{down_kbit}kbit", "quantum", "1514", "prio", "2"],
    ]


def clear_local_qos(dev: str | None = None, ifb_dev: str = IFB_DEV) -> None:
    clear_mangle_rules()
    if dev is None:
        uplink = discover_uplink()
        dev = uplink.dev if uplink else None
    if dev:
        subprocess.run(["tc", "qdisc", "del", "dev", dev, "ingress"], capture_output=True, check=False, timeout=5)
        subprocess.run(["tc", "qdisc", "del", "dev", dev, "root"], capture_output=True, check=False, timeout=5)
    subprocess.run(["ip", "link", "del", "dev", ifb_dev], capture_output=True, check=False, timeout=5)


def write_status(payload: dict[str, Any], path: str = STATUS_FILE) -> None:
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except OSError:
        pass


class ZoomNetQosManager:
    """Orchestrates local Zoom priority lane + dynamic analog LAN beacons."""

    def __init__(self, uid: int) -> None:
        self.uid = uid
        self.controller = AnalogThrottleController()
        self.active = False
        self.uplink: UplinkInfo | None = None
        self.applied_dev: str | None = None
        self.applied_rates: tuple[int, int] | None = None
        self.applied_cgroups: tuple[str, ...] = ()
        self.last_beacon_at = 0.0
        self.last_beacon_throttle = -1.0
        self.last_nic_sample: tuple[float, int, int] | None = None

    def _measure_local_bw(self, dev: str, now: float) -> tuple[float, float]:
        counters = read_nic_bytes(dev)
        if counters is None:
            return 0.0, 0.0
        rx, tx = counters
        prev = self.last_nic_sample
        self.last_nic_sample = (now, rx, tx)
        if prev is None or now <= prev[0]:
            return 0.0, 0.0
        dt = now - prev[0]
        rx_kbit = max(0.0, (rx - prev[1]) * 8.0 / 1000.0 / dt)
        tx_kbit = max(0.0, (tx - prev[2]) * 8.0 / 1000.0 / dt)
        return tx_kbit, rx_kbit

    def _install_local(self, uplink: UplinkInfo, up_kbit: int, down_kbit: int, zoom_cgroups: tuple[str, ...]) -> None:
        for mod in ("ifb", "sch_htb", "sch_fq_codel", "sch_ingress", "act_mirred", "act_connmark", "cls_flower", "cls_fw", "cls_matchall", "xt_cgroup", "xt_connmark", "xt_DSCP"):
            subprocess.run(["modprobe", mod], capture_output=True, check=False, timeout=5)
        clear_local_qos(uplink.dev, IFB_DEV)
        apply_mangle_rules(zoom_cgroups)
        res = subprocess.run(["ip", "link", "add", IFB_DEV, "type", "ifb"], capture_output=True, text=True, timeout=5)
        if res.returncode != 0 and "File exists" not in res.stderr:
            raise RuntimeError(f"failed to create {IFB_DEV}: {res.stderr.strip()}")
        for cmd in build_local_apply_commands(
            uplink.dev, IFB_DEV, up_kbit, down_kbit, uplink.lan_v4_cidrs, uplink.lan_v6_cidrs
        ):
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                clear_local_qos(uplink.dev, IFB_DEV)
                raise RuntimeError(f"local tc failed ({' '.join(cmd)}): {r.stderr.strip()}")
        self.applied_dev = uplink.dev
        self.applied_rates = (up_kbit, down_kbit)
        self.applied_cgroups = zoom_cgroups

    def _update_local_rates(self, uplink: UplinkInfo, up_kbit: int, down_kbit: int) -> None:
        if self.applied_rates is not None:
            old_up, old_down = self.applied_rates
            if abs(up_kbit - old_up) < max(50, int(old_up * 0.05)) and abs(down_kbit - old_down) < max(200, int(old_down * 0.05)):
                return
        for cmd in build_local_rate_update_commands(uplink.dev, IFB_DEV, up_kbit, down_kbit):
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                raise RuntimeError(f"local tc rate update failed: {r.stderr.strip()}")
        self.applied_rates = (up_kbit, down_kbit)

    def tick(self, zoom_active: bool) -> None:
        now = time.monotonic()
        if not zoom_active:
            if self.active or self.applied_dev is not None:
                uplink = self.uplink or discover_uplink()
                if uplink is not None:
                    for i in range(3):
                        send_lan_beacon(uplink, "idle", MAX_UP_KBIT, MAX_DOWN_KBIT, 0.0)
                        if i < 2:
                            time.sleep(0.25)
                clear_local_qos(self.applied_dev, IFB_DEV)
                print("net-qos: Zoom meeting ended; restored full speed locally and notified same-LAN Dells", flush=True)
                self.active = False
                self.applied_dev = None
                self.applied_rates = None
                self.applied_cgroups = ()
                self.last_nic_sample = None
                self.controller.reset()
                write_status({"state": "idle", "zoom_active": False, "updated_at": int(time.time())})
            return

        uplink = discover_uplink()
        self.uplink = uplink
        if uplink is None:
            return

        if not self.active:
            self.active = True
            self.controller.reset()
            self.last_nic_sample = None
            self.last_beacon_at = 0.0
            self.last_beacon_throttle = -1.0

        tx_kbit, rx_kbit = self._measure_local_bw(uplink.dev, now)
        rtt_ms, lost_all = probe_wan_rtt_ms()
        step = self.controller.update(rtt_ms, lost_all=lost_all, local_tx_kbit=tx_kbit, local_rx_kbit=rx_kbit)

        zoom_cgroups = find_zoom_cgroups(self.uid)
        try:
            if self.applied_dev != uplink.dev:
                self._install_local(uplink, step.up_kbit, step.down_kbit, zoom_cgroups)
                print(
                    f"net-qos: Zoom priority lane active on {uplink.dev} "
                    f"(cgroups={list(zoom_cgroups)}, bulk up={step.up_kbit}kbit down={step.down_kbit}kbit)",
                    flush=True,
                )
            else:
                if zoom_cgroups != self.applied_cgroups:
                    apply_mangle_rules(zoom_cgroups)
                    self.applied_cgroups = zoom_cgroups
                self._update_local_rates(uplink, step.up_kbit, step.down_kbit)
        except RuntimeError as exc:
            print(f"net-qos: WARNING local tc error: {exc}", file=sys.stderr, flush=True)

        targets_sent: list[str] = []
        if now - self.last_beacon_at >= BEACON_INTERVAL_S or abs(step.throttle - self.last_beacon_throttle) >= 0.04:
            targets_sent = send_lan_beacon(uplink, "active", step.up_kbit, step.down_kbit, step.throttle)
            self.last_beacon_at = now
            self.last_beacon_throttle = step.throttle

        write_status(
            {
                "state": "active",
                "zoom_active": True,
                "uplink_dev": uplink.dev,
                "private_lan": uplink_is_private_lan(uplink),
                "gateway_ip": uplink.gateway_ip,
                "gateway_mac": uplink.gateway_mac,
                "throttle": round(step.throttle, 3),
                "up_kbit": step.up_kbit,
                "down_kbit": step.down_kbit,
                "rtt_ms": round(step.rtt_ms, 2) if step.rtt_ms is not None else None,
                "baseline_rtt_ms": round(step.baseline_rtt_ms, 2) if step.baseline_rtt_ms is not None else None,
                "delta_rtt_ms": round(step.delta_rtt_ms, 2) if step.delta_rtt_ms is not None else None,
                "local_tx_kbit": round(step.local_tx_kbit, 1),
                "local_rx_kbit": round(step.local_rx_kbit, 1),
                "zoom_cgroups": list(zoom_cgroups),
                "beacon_targets": [f"{m}:{ip}" for m, ip in compute_beacon_targets(uplink)],
                "last_beacon_sent": targets_sent,
                "updated_at": int(time.time()),
            }
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zoom network QoS helper.")
    parser.add_argument("--clear", action="store_true", help="Remove local tc/mangle rules and send idle beacon.")
    parser.add_argument("--send-beacon", choices=("active", "idle"), help="Send a single TTL=1 LAN beacon.")
    parser.add_argument("--up-kbit", type=int, default=1500)
    parser.add_argument("--down-kbit", type=int, default=12000)
    parser.add_argument("--throttle", type=float, default=0.65)
    parser.add_argument("--probe", action="store_true", help="Print discovered uplink and live RTT probe.")
    args = parser.parse_args(argv)

    if args.clear:
        uplink = discover_uplink()
        if uplink is not None:
            send_lan_beacon(uplink, "idle", MAX_UP_KBIT, MAX_DOWN_KBIT, 0.0)
        clear_local_qos(uplink.dev if uplink else None, IFB_DEV)
        write_status({"state": "stopped", "zoom_active": False, "updated_at": int(time.time())})
        return 0
    if args.send_beacon:
        uplink = discover_uplink()
        sent = send_lan_beacon(uplink, args.send_beacon, args.up_kbit, args.down_kbit, args.throttle)
        print(json.dumps({"uplink": uplink.dev if uplink else None, "sent": sent}))
        return 0
    if args.probe:
        uplink = discover_uplink()
        rtt_ms, lost = probe_wan_rtt_ms()
        print(
            json.dumps(
                {
                    "uplink": uplink.dev if uplink else None,
                    "private_lan": uplink_is_private_lan(uplink),
                    "gateway_ip": uplink.gateway_ip if uplink else None,
                    "gateway_mac": uplink.gateway_mac if uplink else None,
                    "targets": compute_beacon_targets(uplink),
                    "rtt_ms": rtt_ms,
                    "lost_all": lost,
                },
                indent=2,
            )
        )
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
