"""Bounded, on-demand Linux process and CPU accounting."""

import os
from pathlib import Path
import time

from .common import result, unavailable


PROCFS = Path("/proc")
SAMPLE_SECONDS = 1.0
ROWS_PER_RANKING = 10


def cpu_ticks():
    with (PROCFS / "stat").open() as stat:
        return [int(value) for value in stat.readline().split()[1:]]


def _host_ticks():
    try:
        ticks = cpu_ticks()
    except (OSError, ValueError):
        return None
    # Guest ticks are already included in user and nice ticks.
    return ticks[:8] if len(ticks) >= 8 else None


def _host_cpu_percent(before, after):
    if before is None or after is None:
        return None
    delta = [end - start for start, end in zip(before, after)]
    total = sum(delta)
    if total <= 0 or min(delta) < 0:
        return None
    return round(100 * (total - delta[3] - delta[4]) / total, 1)


def _read_process(path, page_size):
    text = (path / "stat").read_text(encoding="utf-8", errors="replace")
    pid, _, rest = text.partition(" (")
    name, _, tail = rest.rpartition(") ")
    fields = tail.split()
    # Field 3 (state) starts the fixed-position fields after the name.
    if fields[0] in ("Z", "X", "x"):
        return None
    return {
        "pid": int(pid),
        "name": name,
        "state": fields[0],
        "user_cpu_ticks": int(fields[11]),
        "system_cpu_ticks": int(fields[12]),
        "start_time_ticks": int(fields[19]),
        "rss_bytes": int(fields[21]) * page_size,
    }


def _scan_processes(page_size):
    rows = {}
    scanned = unreadable = 0
    for path in PROCFS.iterdir():
        if not path.name.isascii() or not path.name.isdecimal():
            continue
        scanned += 1
        try:
            row = _read_process(path, page_size)
        except (OSError, ValueError, IndexError):
            # Exiting and newly inaccessible processes are normal during a scan.
            unreadable += 1
            continue
        if row is not None:
            rows[(row["pid"], row["start_time_ticks"])] = row
    return rows, scanned, unreadable


def process_snapshot():
    try:
        boot_id = (PROCFS / "sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        boot_id = ""
    if not boot_id:
        unavailable("The Linux boot ID is unreadable.", "process_boot_id_unavailable")

    tick_rate = os.sysconf("SC_CLK_TCK")
    page_size = os.sysconf("SC_PAGE_SIZE")
    started = time.monotonic()
    host_before = _host_ticks()
    before, _, _ = _scan_processes(page_size)
    time.sleep(max(0, started + SAMPLE_SECONDS - time.monotonic()))
    elapsed = time.monotonic() - started
    host_after = _host_ticks()
    after, scanned, unreadable = _scan_processes(page_size)

    for identity, row in after.items():
        row["cpu_percent"] = None
        previous = before.get(identity)
        if previous is not None:
            user_ticks = row["user_cpu_ticks"] - previous["user_cpu_ticks"]
            system_ticks = row["system_cpu_ticks"] - previous["system_cpu_ticks"]
            if user_ticks >= 0 and system_ticks >= 0:
                row["cpu_percent"] = round(
                    100 * (user_ticks + system_ticks) / (tick_rate * elapsed), 1
                )

    top_cpu = sorted(
        (row for row in after.values() if row["cpu_percent"] is not None),
        key=lambda row: (-row["cpu_percent"], row["pid"]),
    )[:ROWS_PER_RANKING]
    top_rss = sorted(
        after.values(), key=lambda row: (-row["rss_bytes"], row["pid"])
    )[:ROWS_PER_RANKING]
    entries = list({row["pid"]: row for row in top_cpu + top_rss}.values())
    host_cpu_percent = _host_cpu_percent(host_before, host_after)
    data = {
        "schema_version": 1,
        "boot_id": boot_id,
        "sample_interval_seconds": elapsed,
        "clock_ticks_per_second": tick_rate,
        "host_cpu_percent": host_cpu_percent,
        "process_scope": "readable_procfs",
        "scanned_processes": scanned,
        "observed_processes": len(after),
        "returned_processes": len(entries),
        "unreadable_processes": unreadable,
        "truncated": len(entries) < len(after),
        "entries": entries,
    }
    if host_cpu_percent is None:
        return result(data, "partial", "Host CPU counters could not be compared.")
    return result(data)
