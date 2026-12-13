"""Summarize comparable repetitions from one REALITY benchmark invocation."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median

DIMENSIONS = ("layout", "routing", "flow", "workers", "profile", "workload", "direction", "streams", "idle")
METRICS = ("download_mbps", "upload_mbps", "cpu_seconds_per_gib", "requests_per_s",
           "cpu_ms_per_request", "peak_rss_kib",
           "host_busy_s_per_gib", "host_softirq_s_per_gib",
           "process_system_s", "host_system_s", "host_softirq_s", "client_tcp_retransmits",
           "server_tcp_retransmits", "p50_ms", "p95_ms", "p99_ms")
NORMALIZED = {"host_busy_s_per_gib": "host_busy_s", "host_softirq_s_per_gib": "host_softirq_s",
              "syscalls_per_gib": "syscall_count"}


def groups(rows):
    result = defaultdict(list)
    for row in rows:
        key = tuple(row.get(field, "single" if field == "layout" else 0)
                    for field in DIMENSIONS)
        mode = ""
        if row.get("workload") == "iperf" and row.get("direction") == "duplex":
            mode = row.get("iperf_duplex") or "native"
        result[(*key, mode, row["build"], row["traced"])].append(row)
    return result


def metric_value(row, field):
    if field in NORMALIZED:
        n = row.get("upload_bytes", 0) + row.get("download_bytes", 0)
        value = row.get(NORMALIZED[field])
        if n and value is not None and row["workload"] != "short":
            return value * 1024**3 / n
        return None
    if field.endswith("_ms"):
        return (row.get("latency") or {}).get(field)
    return row.get(field)


def estimate(rows, field):
    values = [metric_value(row, field) for row in rows]
    values = [value for value in values if value is not None]
    return median(values) if values else None


def show(value, base=None):
    if value is None:
        return "—"
    if base:
        return f"{value:.2f} ({value / base - 1:+.1%})"
    return f"{value:.2f}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--baseline", help="build label for relative changes in matched cases")
    args = parser.parse_args()
    with args.results.open() as file:
        trials = groups(json.loads(line) for line in file)
    if not trials or (args.baseline and not any(k[-2] == args.baseline for k in trials)):
        parser.error("no results for the selected baseline")
    columns = ("case", "build", "n", *METRICS)
    print("| " + " | ".join(columns) + " |")
    print("| " + " | ".join("---" for _ in columns) + " |")
    for key, rows in sorted(trials.items()):
        *case, build, traced = key
        if traced:
            continue
        baseline = trials.get((*case, args.baseline, False), []) if build != args.baseline else []
        matched = baseline and {row["repetition"] for row in rows} == {
            row["repetition"] for row in baseline}
        relative_to = baseline if matched else []
        measurements = [show(estimate(rows, metric), estimate(relative_to, metric)) for metric in METRICS]
        samples = str(len(rows))
        if args.baseline and build != args.baseline and not matched:
            samples += " (unmatched)"
        print("| " + " | ".join(("/".join(map(str, case)), build, samples, *measurements)) + " |")
    traced_runs = [(key, rows) for key, rows in sorted(trials.items()) if key[-1]]
    if traced_runs:
        print("\nSeparate strace runs, median syscall count\n")
        for key, rows in traced_runs:
            total = show(estimate(rows, "syscall_count"))
            normalized = show(estimate(rows, "syscalls_per_gib"))
            print(f"- {'/'.join(map(str, key[:-1]))} (n={len(rows)}): {total}, {normalized} per GiB")


if __name__ == "__main__":
    main()
