# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Sample logical CPUs and publish one 2× panel image of physical-core load."""

import os
from pathlib import Path
import struct
import sys
import time
import zlib

GRID = 8
CELL = 10
SIZE = GRID * CELL
GUTTER = bytes((18, 22, 29))
MISSING = bytes((30, 36, 46))
PALETTE = (
    (24, 43, 59),
    (24, 151, 195),
    (250, 181, 64),
    (247, 75, 69),
)


def topology(cpus):
    """SMT siblings share a topology list, even when CPU IDs are sparse."""
    groups = {}
    for cpu in sorted(cpus):
        path = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list")
        try:
            siblings = path.read_text().strip()
        except FileNotFoundError:
            continue
        groups.setdefault(siblings, []).append(cpu)
    return list(groups.values())


def sample():
    counters = {}
    with open("/proc/stat", encoding="ascii") as stats:
        next(stats)  # Aggregate CPU line.
        for line in stats:
            name, *fields = line.split()
            if not name.startswith("cpu"):
                break
            # guest and guest_nice are already counted in user and nice.
            times = list(map(int, fields[:8]))
            counters[int(name[3:])] = (sum(times), times[3] + times[4])
    return counters


def utilization(threads, before, after):
    total = idle = 0
    for cpu in threads:
        if cpu in before and cpu in after:
            old_total, old_idle = before[cpu]
            new_total, new_idle = after[cpu]
            total += max(0, new_total - old_total)
            idle += max(0, new_idle - old_idle)
    return max(0, (total - idle) / total) if total else None


def color(load):
    if load is None:
        return MISSING
    position = load * (len(PALETTE) - 1)
    index = min(int(position), len(PALETTE) - 2)
    weight = position - index
    return bytes(
        round(start + (end - start) * weight)
        for start, end in zip(PALETTE[index], PALETTE[index + 1], strict=True)
    )


def chunk(kind, data):
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data))
    )


def frame(loads):
    colors = [color(load) for load in loads[: GRID * GRID]]
    colors.extend([MISSING] * (GRID * GRID - len(colors)))
    rows = []
    for offset in range(0, len(colors), GRID):
        row = b"\0" + b"".join(
            shade * (CELL - 2) + GUTTER * 2 for shade in colors[offset : offset + GRID]
        )
        rows.extend([row] * (CELL - 2))
        rows.extend([b"\0" + GUTTER * SIZE] * 2)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", SIZE, SIZE, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + chunk(b"IEND", b"")
    )


def main():
    destination = Path(sys.argv[1]) / "frame.png"
    pending = destination.with_suffix(".tmp")
    before = sample()
    groups = topology(before)
    while True:
        time.sleep(1)
        after = sample()
        if before.keys() != after.keys():
            groups = topology(after)
        pending.write_bytes(frame([utilization(group, before, after) for group in groups]))
        os.replace(pending, destination)
        before = after


if __name__ == "__main__":
    main()
