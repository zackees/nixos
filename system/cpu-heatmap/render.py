# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow==12.3.0"]
# ///
"""Sample logical CPUs and publish one 2× panel image of total load, pressure and physical-core load.

The total and the grid are CPU *busy* time: /proc/stat counts a CPU that is waiting on a disk as iowait,
and that is idle here. Busy time also stops at 100% however many tasks are queued, so neither says whether
work is waiting. The two thin strips do: the share of the last second in which at least one task was
stalled for a CPU (left) or for I/O (right), from /proc/pressure. On 2026-12-24 this box read 95% busy with
300-550 runnable tasks for 128 threads, a 31% CPU stall and a 4% I/O stall.
"""

import os
from pathlib import Path
import sys
import time

from PIL import Image, ImageDraw, ImageFont

GRID = 8
CELL = 10
SIZE = GRID * CELL
BAR_WIDTH = 72
GAP = 8
STRIP = 12
STRIP_GAP = 4
STRIPS_WIDTH = 2 * STRIP + STRIP_GAP
# A task stalled half the time is already as bad as the colour scale needs to say.
PRESSURE_RED = 0.5
GUTTER = (18, 22, 29)
MISSING = (30, 36, 46)
LABEL_FONT = ImageFont.load_default(size=22)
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


def stalled(resource):
    """Microseconds since boot in which some task was stalled on `resource`; None without PSI."""
    try:
        with open(f"/proc/pressure/{resource}", encoding="ascii") as pressure:
            for line in pressure:
                if line.startswith("some"):
                    return int(line.rsplit("total=", 1)[1])
    except (FileNotFoundError, PermissionError, ValueError, IndexError):
        pass
    return None


def pressure(before, after, elapsed):
    if before is None or after is None or elapsed <= 0:
        return None
    return min(1.0, max(0.0, (after - before) / (elapsed * 1_000_000)))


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
    return tuple(
        round(start + (end - start) * weight)
        for start, end in zip(PALETTE[index], PALETTE[index + 1], strict=True)
    )


def frame(loads, overall, pressures=(None, None)):
    strips_left = BAR_WIDTH + GAP
    grid_left = strips_left + STRIPS_WIDTH + GAP
    image = Image.new("RGB", (grid_left + SIZE, SIZE), GUTTER)
    draw = ImageDraw.Draw(image)
    for index in range(GRID * GRID):
        row, column = divmod(index, GRID)
        x = grid_left + column * CELL
        y = row * CELL
        shade = color(loads[index]) if index < len(loads) else MISSING
        draw.rectangle((x, y, x + CELL - 3, y + CELL - 3), fill=shade)

    for index, stall in enumerate(pressures):
        x = strips_left + index * (STRIP + STRIP_GAP)
        draw.rectangle((x, 0, x + STRIP - 1, SIZE - 1), fill=MISSING if stall is None else PALETTE[0])
        filled = round((stall or 0) * SIZE)
        if filled:
            draw.rectangle((x, SIZE - filled, x + STRIP - 1, SIZE - 1), fill=color(min(1.0, stall / PRESSURE_RED)))

    draw.rectangle((0, 0, BAR_WIDTH - 1, SIZE - 1), fill=PALETTE[0])
    label = "—"
    if overall is not None:
        label = f"{overall:.0%}"
        filled = round(overall * SIZE)
        if filled:
            draw.rectangle((0, SIZE - filled, BAR_WIDTH - 1, SIZE - 1), fill=PALETTE[1])
    draw.text(
        (BAR_WIDTH // 2, SIZE // 2), label, anchor="mm", font=LABEL_FONT,
        fill="white", stroke_width=2, stroke_fill=GUTTER,
    )
    return image


def main():
    destination = Path(sys.argv[1]) / "frame.png"
    pending = destination.with_suffix(".tmp")
    before = sample()
    stalls = (stalled("cpu"), stalled("io"))
    clock = time.monotonic()
    groups = topology(before)
    while True:
        time.sleep(1)
        after = sample()
        now_stalls = (stalled("cpu"), stalled("io"))
        now = time.monotonic()
        pressures = tuple(pressure(old, new, now - clock) for old, new in zip(stalls, now_stalls, strict=True))
        stalls, clock = now_stalls, now
        if before.keys() != after.keys():
            groups = topology(after)
        loads = [utilization(group, before, after) for group in groups]
        overall = utilization(after.keys(), before, after)
        frame(loads, overall, pressures).save(pending, format="PNG")
        os.replace(pending, destination)
        before = after


if __name__ == "__main__":
    main()
