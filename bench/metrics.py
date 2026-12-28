"""Resource observations and private records for standalone benchmarks."""

import json
import os
import re
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path


def save(path: Path, data: dict):
    """Replace a measurement record in an exclusively controlled benchmark directory."""
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(data, indent=2) + "\n")
    pending.replace(path)


def scope_snapshot(expected=None, *, partial=True):
    """Return a private scope identity and counters, never ancestor totals."""
    def counters(name):
        try:
            return dict(row.split() for row in (group / name).read_text().splitlines())
        except (OSError, ValueError):
            if not partial:
                raise
            return {}

    def number(fields, key):
        try:
            return int(fields[key])
        except (KeyError, ValueError):
            if not partial:
                raise
            return None

    try:
        line, = Path("/proc/self/cgroup").read_text().splitlines()
        if not re.fullmatch(r"0::/(?:[^/]+/)*run-[^/]+\.scope", line) or ".." in Path(line).parts:
            return None, None
        group = Path("/sys/fs/cgroup") / line[4:]
        if expected is not None and group != expected:
            return None, None
        if (group / "cgroup.procs").read_text().split() != [str(os.getpid())] or any(
                p.is_dir() for p in group.iterdir()):
            return None, None
        events, stats = counters("memory.events"), counters("memory.stat")
        try:
            peak = int((group / "memory.peak").read_text())
        except (OSError, ValueError):
            if not partial:
                raise
            peak = None
        values = {"cpu_usec": number(counters("cpu.stat"), "usage_usec"),
                  "peak_including_cache_bytes": peak, "max_events": number(events, "max"),
                  "oom_kills": number(events, "oom_kill"),
                  "reclaimed_pages": number(stats, "pgsteal") if "pgsteal" in stats else None}
        if partial:
            values["oom_events"] = number(events, "oom")
    except (OSError, ValueError, KeyError):
        return None, None
    return (group, values) if any(v is not None for v in values.values()) else (None, None)


def scan_home(home, stop, deadline):
    """Count allocated blocks once per inode, even across a rename during traversal."""
    seen = set()
    total = races = 0

    def visit(name, parent=None):
        nonlocal total, races
        fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    if stop.is_set() or time.monotonic_ns() >= deadline:
                        return False
                    try:
                        info = entry.stat(follow_symlinks=False)
                        key = info.st_dev, info.st_ino
                        if key in seen:
                            continue
                        seen.add(key)
                        total += info.st_blocks * 512
                        if stat.S_ISDIR(info.st_mode) and not visit(entry.name, fd):
                            return False
                    except (FileNotFoundError, NotADirectoryError):
                        races += 1
            return True
        finally:
            os.close(fd)

    if visit(home):
        return total, races


@contextmanager
def sample_disk(home, interval_ms, deadline):
    if interval_ms is None:
        yield None
        return
    stop = threading.Event()
    stats = dict(samples=0, races=0, scan_ns=0, periodic_max_bytes=None)

    def observe():
        cpu = time.thread_time_ns()
        try:
            while not stop.is_set() and time.monotonic_ns() < deadline:
                start = time.monotonic_ns()
                sample = scan_home(home, stop, deadline)
                stats["scan_ns"] += time.monotonic_ns() - start
                if sample is None:
                    break
                size, races = sample
                stats["samples"] += 1
                stats["races"] += races
                stats["periodic_max_bytes"] = max(size, stats["periodic_max_bytes"] or 0)
                stop.wait(interval_ms / 1000)
        finally:
            stats["thread_cpu_ns"] = time.thread_time_ns() - cpu

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            task = pool.submit(observe)
            yield stats
        finally:
            stop.set()
    task.result()
