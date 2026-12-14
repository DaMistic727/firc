#!/usr/bin/env python3
"""Summarize two Linux snapshots and delivered traffic on the workstation."""

import argparse
import json
import math
from pathlib import Path


def uptime(path):
    return float(path.read_text().split()[0])


def snapshot(path):
    if not (path / "complete").is_file():
        raise ValueError(f"{path}: incomplete snapshot")
    stat = (path / "stat").read_text().splitlines()
    task_stat = (path / "task.stat").read_text()
    task = task_stat.rsplit(")", 1)[1].split()
    boot_id = path / "boot_id"
    softirqs = path / "softirqs"
    task_status = (path / "task.status").read_text().splitlines()
    cpu_lines = {}
    for line in stat:
        parts = line.split()
        if parts and parts[0].startswith("cpu") and (parts[0] == "cpu" or parts[0][3:].isdigit()):
            cpu_lines[parts[0]] = list(map(int, parts[1:9]))
    return {
        "hz": (path / "user_hz").read_text().strip(),
        "pid": int(task_stat.split()[0]),
        "start": int(task[19]),
        "boot": boot_id.read_text().strip() if boot_id.is_file() else
                next(line for line in stat if line.startswith("btime ")),
        "time": uptime(path / "uptime"),
        "time_after": uptime(path / "uptime.after"),
        "cpu": cpu_lines,
        "task": [int(task[11]), int(task[12])],
        "memory": {parts[0][:-1]: int(parts[1]) for line in task_status
                   if (parts := line.split()) and parts[0] in ("VmRSS:", "VmHWM:")},
        "softirq": read_softirqs(softirqs) if softirqs.is_file() else None,
    }


def read_softirqs(path):
    header, *rows = path.read_text().splitlines()
    cpus = [cpu.lower() for cpu in header.split()]
    return {name.strip(): dict(zip(cpus, map(int, values.split()), strict=True))
            for line in rows for name, separator, values in [line.partition(":")]
            if separator}


def delta(before, after):
    changes = [end - start for start, end in zip(before, after, strict=True)]
    if min(changes) < 0:
        raise ValueError("one or more counters went backward")
    return changes


def softirq_counts(before, after):
    if before is None or after is None:
        return None
    if before.keys() != after.keys():
        raise ValueError("different softirq fields in snapshots")
    counts = {}
    for name in before:
        if before[name].keys() != after[name].keys():
            raise ValueError("different softirq CPUs in snapshots")
        counts[name] = {cpu: after[name][cpu] - before[name][cpu] for cpu in before[name]}
        if min(counts[name].values()) < 0:
            raise ValueError(f"{name}: softirq counter went backward")
    return counts


def iperf_result(path):
    report = json.loads(path.read_text())
    if report.get("error"):
        raise ValueError(f"{path}: {report['error']}")
    received = [report["end"]["sum_received"]]
    if reverse := report["end"].get("sum_received_bidir_reverse"):
        received.append(reverse)
    deliveries = [{"bytes": int(row["bytes"]), "seconds": float(row["seconds"]),
                   "mbps": int(row["bytes"]) * 8e-6 / float(row["seconds"]),
                   "jitter_ms": row.get("jitter_ms"), "loss_percent": row.get("lost_percent")}
                  for row in received]
    if any(row["bytes"] <= 0 or row["seconds"] <= 0 for row in deliveries):
        raise ValueError(f"{path}: empty received direction")
    return {"file": str(path), "received": deliveries}


def latency(path):
    samples = [float(line) for line in path.read_text().splitlines() if line.strip()]
    if not samples or any(sample < 0 or not math.isfinite(sample) for sample in samples):
        raise ValueError(f"{path}: expected nonnegative, finite times in milliseconds")
    ordered = sorted(samples)
    return {"count": len(ordered), **{f"p{p}_ms": ordered[math.ceil(p * len(ordered) / 100) - 1]
                                     for p in (50, 95, 99, 100)}}


def summarize(before, after, hz, delivered):
    if any(before[key] != after[key] for key in ("pid", "start", "boot")):
        raise ValueError("PID, task start time or kernel boot changed")
    if set(before["cpu"]) != set(after["cpu"]):
        raise ValueError("CPU set changed between snapshots")
    if after["time"] <= before["time_after"]:
        raise ValueError("snapshots overlapped or time ran backward")
    cpus = {}
    for name, start in before["cpu"].items():
        end = after["cpu"][name]
        wait = end[4] - start[4]
        user, nice, system, idle, irq, softirq, steal = delta(start[:4] + start[5:], end[:4] + end[5:])
        busy = user + nice + system + irq + softirq
        total = busy + idle + wait + steal
        cpus[name] = {"busy_percent": 100 * busy / total if total > 0 and wait >= 0 else None,
                      "busy_ticks": busy, "system_ticks": system, "irq_ticks": irq,
                      "softirq_ticks": softirq, "softirq_s": softirq / hz if hz else None,
                      "iowait_ticks": wait if wait >= 0 else None}
    user, system = delta(before["task"], after["task"])
    gib = delivered / 1024**3 if delivered else None
    host = cpus["cpu"]
    return {
        "elapsed_s": after["time"] - before["time"],
        "snapshot_span_s": [before["time_after"] - before["time"],
                            after["time_after"] - after["time"]],
        "user_hz": hz, "received_bytes": delivered, "cpu": cpus,
        "collection_window_mbps": delivered * 8e-6 / (after["time"] - before["time"])
        if delivered else None,
        "softirq_counts": softirq_counts(before["softirq"], after["softirq"]),
        "process_user_ticks": user, "process_system_ticks": system,
        "process_cpu_s": (user + system) / hz if hz else None,
        "process_cpu_s_per_gib": (user + system) / hz / gib if hz and gib else None,
        "host_cpu_s_per_gib": host["busy_ticks"] / hz / gib if hz and gib else None,
        "host_softirq_s_per_gib": host["softirq_ticks"] / hz / gib if hz and gib else None,
        "memory_before_kib": before["memory"], "memory_after_kib": after["memory"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    traffic = parser.add_mutually_exclusive_group()
    traffic.add_argument("--iperf", type=Path, action="append", help="iperf JSON per concurrent session")
    traffic.add_argument("--bytes", type=int, help="known delivered bytes from the traffic generator")
    parser.add_argument("--hz", type=int, help="verified router USER_HZ when getconf is unavailable")
    parser.add_argument("--latency-ms", type=Path, help="one successful latency sample in ms per line")
    args = parser.parse_args()
    if (args.hz is not None and args.hz <= 0) or (args.bytes is not None and args.bytes <= 0):
        parser.error("--hz and --bytes must be positive")
    try:
        before, after = snapshot(args.before), snapshot(args.after)
        if before["hz"] != after["hz"]:
            raise ValueError("router USER_HZ metadata changed")
        measured_hz = None if before["hz"] == "unknown" else int(before["hz"])
        if args.hz and measured_hz and args.hz != measured_hz:
            raise ValueError("--hz conflicts with the router's getconf result")
        traffic = [iperf_result(path) for path in args.iperf or []]
        delivered = sum(row["bytes"] for test in traffic for row in test["received"]) if traffic else args.bytes
        result = summarize(before, after, args.hz or measured_hz, delivered)
        result["traffic"] = traffic
        result["latency"] = latency(args.latency_ms) if args.latency_ms else None
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, KeyError, IndexError, ZeroDivisionError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
