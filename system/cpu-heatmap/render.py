# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow==12.3.0"]
# ///
"""Sample logical CPUs and publish one 2× panel image of total and physical-core load."""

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


def frame(loads, overall):
    grid_left = BAR_WIDTH + GAP
    image = Image.new("RGB", (grid_left + SIZE, SIZE), GUTTER)
    draw = ImageDraw.Draw(image)
    for index in range(GRID * GRID):
        row, column = divmod(index, GRID)
        x = grid_left + column * CELL
        y = row * CELL
        shade = color(loads[index]) if index < len(loads) else MISSING
        draw.rectangle((x, y, x + CELL - 3, y + CELL - 3), fill=shade)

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
    groups = topology(before)
    while True:
        time.sleep(1)
        after = sample()
        if before.keys() != after.keys():
            groups = topology(after)
        loads = [utilization(group, before, after) for group in groups]
        overall = utilization(after.keys(), before, after)
        frame(loads, overall).save(pending, format="PNG")
        os.replace(pending, destination)
        before = after


if __name__ == "__main__":
    main()
