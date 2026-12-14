#!/usr/bin/env python3
"""Compare tunvless builds against a local Xray REALITY node on Linux."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
from threading import Event
import time
import uuid

from resources import ResourceSampler, cgroup_command, process_cgroup

SERVER = "10.93.1.1"
CLIENT = "10.93.0.2"
TARGET = "203.0.113.9"
MASK = "mask.firc.test"
SID = "0123456789abcdef"
PORT = 18443
REDIR = 3600
EXPERIMENT_OPTIONS = ("STEER_VISION_SPLICE", "STEER_KERNEL_TCP_WORKERS",
                      "STEER_VISION_SPLICE_STATS", "STEER_TUN_STATS", "STEER_TUN_NORXGSO",
                      "STEER_TUN_NOGSO", "STEER_TUN_RCVWND")
IPERF_PORT = 5201
IPERF_DOWNLOAD_PORT = 5202
BENCH = Path(__file__).resolve().parent
ORIGIN = BENCH.parent / "vision-origin.py"
HZ = os.sysconf("SC_CLK_TCK")
PROFILES = {
    # RTT ms, loss per direction %, bandwidth per direction Mbit/s.
    "clean": (0, 0, 0),
    "wan": (40, 0, 1000),
    "loss": (40, 0.1, 200),
    "slow": (100, 0.5, 40),
}


def run(*argv, **kwargs):
    return subprocess.run(argv, check=True, text=True, stdout=subprocess.PIPE,
                          timeout=kwargs.pop("timeout", 30), **kwargs).stdout


def in_ns(ns, *argv, **kwargs):
    return run("ip", "netns", "exec", ns, *argv, **kwargs)


def wait_for(predicate, description, timeout=15):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = predicate()
        if result:
            return result
        time.sleep(0.1)
    raise RuntimeError(f"timed out waiting for {description}")


def stop(proc, sig=signal.SIGTERM):
    if proc.poll() is None:
        proc.send_signal(sig)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def background(stack, ns, log, *argv, env=None, cgroup=None):
    command = ["ip", "netns", "exec", ns, *argv]
    # ip netns exec can remount /sys. Join the cgroup before entering the network namespace.
    if cgroup is not None:
        command = cgroup_command(cgroup, command)
    with log.open("ab") as file:
        proc = subprocess.Popen(command,
                                stdin=subprocess.DEVNULL, stdout=file, stderr=file, env=env)
    stack.callback(stop, proc)
    return proc


def setup_network(stack):
    ident = uuid.uuid4().hex[:8]
    client, server, router = (prefix + ident for prefix in ("bvc-", "bvs-", "bvr-"))
    for ns in (client, server, router):
        run("ip", "netns", "add", ns)
        stack.callback(run, "ip", "netns", "delete", ns)
        run("ip", "-n", ns, "link", "set", "lo", "up")
    for ns, dev, transit, address, gateway in (
        (client, "bc0", "brc0", CLIENT, "10.93.0.1"),
        (server, "bs0", "brs0", SERVER, "10.93.1.2"),
    ):
        run("ip", "link", "add", dev, "netns", ns,
            "type", "veth", "peer", "name", transit, "netns", router)
        for owner, iface, addr in ((ns, dev, address), (router, transit, gateway)):
            run("ip", "-n", owner, "addr", "add", addr + "/30", "dev", iface)
            run("ip", "-n", owner, "link", "set", iface, "up")
        other = SERVER if ns == client else CLIENT
        run("ip", "-n", ns, "route", "add", other + "/32", "via", gateway)
    in_ns(router, "sysctl", "-qw", "net.ipv4.ip_forward=1")
    run("ip", "-n", server, "addr", "add", TARGET + "/32", "dev", "lo")
    return client, server, router


def qdisc(ns, dev):
    return json.loads(in_ns(ns, "tc", "-s", "-j", "qdisc", "show", "dev", dev))


def shape(ns, dev, profile, seed=None):
    rtt, loss, rate = PROFILES[profile]
    if profile == "clean":
        if any(row["kind"] == "netem" for row in qdisc(ns, dev)):
            in_ns(ns, "tc", "qdisc", "del", "dev", dev, "root")
        return
    args = ["tc", "qdisc", "replace", "dev", dev, "root", "netem", "limit", "25000",
            "delay", f"{rtt / 2:g}ms", "rate", f"{rate}mbit"]
    if loss:
        args += ["loss", f"{loss:g}%"]
    if seed is not None:
        args += ["seed", str(seed)]
    in_ns(ns, *args)
    if seed is not None and not any(
            row.get("options", {}).get("seed") == seed for row in qdisc(ns, dev)):
        raise RuntimeError(f"netem did not report seed {seed} on {dev}")


def retransmits(ns):
    rows = [row.split()[1:] for row in in_ns(ns, "cat", "/proc/net/snmp").splitlines()
            if row.startswith("Tcp:")]
    return dict(zip(rows[0], map(int, rows[1])))["RetransSegs"]


def process_snapshot(pid):
    proc = Path(f"/proc/{pid}")
    stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    rss = {}
    for line in (proc / "status").read_text().splitlines():
        key, value = line.split(":", 1)
        if key in ("VmRSS", "VmHWM", "Threads"):
            rss[key] = int(value.split()[0])
    if not {"VmRSS", "VmHWM", "Threads"}.issubset(rss):
        raise RuntimeError(f"tunvless process {pid} exited before the resource snapshot")
    threads = {}
    for task in (proc / "task").iterdir():
        try:
            values = (task / "stat").read_text().rsplit(")", 1)[1].split()
        except FileNotFoundError:
            continue
        threads[int(task.name)] = int(values[11]) + int(values[12])
    return dict(user_ticks=int(stat[11]), system_ticks=int(stat[12]), thread_ticks=threads,
                rss_kib=rss["VmRSS"], peak_rss_kib=rss["VmHWM"],
                threads=rss["Threads"], fds=len(list((proc / "fd").iterdir())))


def snapshot(pids):
    result = {}
    for pid in pids:
        for key, value in process_snapshot(pid).items():
            if key == "thread_ticks":
                result.setdefault(key, {}).update(value)
            else:
                result[key] = result.get(key, 0) + value
    cpu = Path("/proc/stat").read_text().splitlines()[0].split()
    result.update(host_system_ticks=int(cpu[3]), host_irq_ticks=int(cpu[6]),
                  host_softirq_ticks=int(cpu[7]),
                  host_busy_ticks=sum(map(int, (cpu[1], cpu[2], cpu[3], cpu[6], cpu[7]))))
    return result


def latency(samples):
    ordered = sorted(samples)
    return {f"p{p}_ms": ordered[math.ceil(p * len(ordered) / 100) - 1] * 1000
            for p in (50, 95, 99)}


def checked_iperf(result, direction):
    if "error" in result:
        raise ValueError(result["error"])
    end = result["end"]
    if direction == "duplex":
        upload = end["sum_received"]["bytes"]
        download = end["sum_received_bidir_reverse"]["bytes"]
    elif direction == "upload":
        upload, download = end["sum_received"]["bytes"], 0
    else:
        upload, download = 0, end["sum_received"]["bytes"]
    if (direction != "download" and upload <= 0) or (direction != "upload" and download <= 0):
        raise ValueError("iperf3 reported an empty receive direction")
    return upload, download


def strace_calls(report):
    rows = report.splitlines()
    header = next((row for row in rows if "usecs/call" in row and row.endswith("syscall")), None)
    total = next((row for row in rows if row.endswith(" total")), None)
    if header is None or total is None:
        raise ValueError("strace summary is missing its header or total")
    # Older strace releases leave the usecs/call total blank.
    start = header.index("usecs/call") + len("usecs/call")
    end = header.index("calls", start) + len("calls")
    return int(total[start:end])


class Lab:
    layout = "single"
    routing_modes = ("tun", "kernel")

    def __init__(self, stack, args, folder):
        self.args, self.folder = args, folder
        self.variant_env = {}
        self.cgroup = None
        self.client, self.server, self.router = setup_network(stack)
        self.cert, self.key = folder / "test.pem", folder / "test.key"
        run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-days", "2", "-keyout", self.key, "-out", self.cert, "-subj", f"/CN={MASK}",
            "-addext", f"subjectAltName=DNS:{MASK}", stderr=subprocess.DEVNULL)
        keys = run(args.xray, "x25519")
        self.private = re.search(r"^PrivateKey:\s+(\S+)", keys, re.M)[1]
        self.public = re.search(r"^(?:PublicKey|Password(?: \(PublicKey\))?):\s+(\S+)", keys, re.M)[1]
        self.uuid = str(uuid.uuid4())
        self.body = folder / "upload.bin"
        self.check_body = folder / "check-upload.bin"
        self.digests = {}
        for path, size in ((self.body, args.mib * 1024**2), (self.check_body, 4 * 1024**2)):
            with path.open("wb") as file:
                file.truncate(size)
            with path.open("rb") as file:
                self.digests[path] = hashlib.file_digest(file, "sha256").hexdigest()
        background(stack, self.server, folder / "cover.log", "openssl", "s_server", "-accept",
                   f"{SERVER}:8443", "-cert", self.cert, "-key", self.key,
                   "-tls1_3", "-alpn", "h2,http/1.1", "-www", "-quiet")
        background(stack, self.server, folder / "origin.log", sys.executable, ORIGIN,
                   TARGET, "8443", self.cert, self.key, "0", "1.3", "--parallel")
        iperf_ports = [IPERF_PORT]
        if args.iperf_duplex == "split" and "iperf" in args.workload and "duplex" in args.direction:
            iperf_ports.append(IPERF_DOWNLOAD_PORT)
        self.target_ports = ",".join(map(str, (*iperf_ports, 8443)))
        for address in (f"{SERVER}:8443", f"{TARGET}:8443"):
            self.listen(self.server, address)

    def start_iperf(self, stack, folder, direction):
        ports = [IPERF_PORT]
        if direction == "duplex" and self.args.iperf_duplex == "split":
            ports.append(IPERF_DOWNLOAD_PORT)
        for port in ports:
            background(stack, self.server, folder / f"iperf-server-{port}.log", "iperf3",
                       "-s", "-B", TARGET, "-p", str(port))
            self.listen(self.server, f"{TARGET}:{port}")

    def listen(self, ns, address):
        wait_for(lambda: address in in_ns(ns, "ss", "-ltn"), f"{address} to listen")

    def start_server(self, stack, flow):
        user = {"id": self.uuid}
        if flow == "vision":
            user["flow"] = "xtls-rprx-vision"
        config = {
            "log": {"loglevel": "warning"},
            "inbounds": [{"listen": SERVER, "port": PORT, "protocol": "vless",
                          "settings": {"clients": [user], "decryption": "none"},
                          "streamSettings": {"network": "tcp", "security": "reality",
                                             "realitySettings": {"dest": SERVER + ":8443", "xver": 0,
                                                                 "serverNames": [MASK],
                                                                 "privateKey": self.private,
                                                                 "shortIds": [SID]}}}],
            "outbounds": [{"protocol": "freedom", "settings": {"finalRules": [
                {"action": "allow", "network": "tcp", "ip": [TARGET], "port": self.target_ports},
                *([{"action": "allow", "network": "udp", "ip": [TARGET], "port": self.target_ports}]
                  if getattr(self.args, "iperf_udp_rate", None) else []),
                {"action": "block", "delay": 0},
            ]}}],
        }
        cfg = self.folder / "xray.json"
        cfg.write_text(json.dumps(config))
        background(stack, self.server, self.folder / f"xray-{flow}.log",
                   self.args.xray, "run", "-c", cfg)
        self.listen(self.server, f"{SERVER}:{PORT}")

    def redirect(self, enabled):
        if enabled:
            in_ns(self.client, "nft", "-f", "-", input=f"""
table ip bench {{
    chain out {{
        type nat hook output priority -100; policy accept;
        ip daddr {TARGET} tcp dport {{ {self.target_ports} }} redirect to :{REDIR}
    }}
    chain verify {{
        type filter hook output priority -99; policy accept;
        ip daddr {TARGET} tcp dport {{ {self.target_ports} }} reject
        tcp dport {REDIR} ct status dnat tcp flags & (syn | ack) == syn counter
    }}
}}""")
        else:
            in_ns(self.client, "nft", "delete", "table", "ip", "bench")

    def redirected(self):
        rules = json.loads(in_ns(self.client, "nft", "-j", "list", "table", "ip", "bench"))
        counts = {}
        for item in rules["nftables"]:
            if (rule := item.get("rule")) is None:
                continue
            for expr in rule["expr"]:
                if "counter" in expr:
                    chain = rule["chain"]
                    counts[chain] = counts.get(chain, 0) + expr["counter"]["packets"]
        return counts

    def shape_line(self, profile):
        setting = "on" if profile == "clean" else "off"
        for ns, dev in ((self.client, "bc0"), (self.server, "bs0"),
                        (self.router, "brc0"), (self.router, "brs0")):
            in_ns(ns, "ethtool", "-K", dev, "tso", setting, "gso", setting, "gro", setting)
        for dev in ("brc0", "brs0"):
            shape(self.router, dev, profile)

    def network_counters(self):
        return dict(client_retransmits=retransmits(self.client), server_retransmits=retransmits(self.server),
                    upload_qdisc=qdisc(self.router, "brs0"), download_qdisc=qdisc(self.router, "brc0"))

    def start_process(self, stack, binary, flow, workers, log, trace, dev, port, route):
        link = (f"vless://{self.uuid}@{SERVER}:{PORT}?encryption=none&type=tcp&security=reality"
                f"&sni={MASK}&pbk={self.public}&sid={SID}&fp=chrome")
        if flow == "vision":
            link += "&flow=xtls-rprx-vision"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("STEER_TUN_") and k not in EXPERIMENT_OPTIONS}
        env.update(self.variant_env)
        env["STEER_TUN_THREADS"] = str(workers)
        if trace:
            env["STEER_TUN_TRACE"] = "1"
        cmd = ["taskset", "-c", self.args.cpus] if self.args.cpus else []
        cmd += [binary, link, "-d", dev, "--interval", "3600",
                "--check-url", f"https://{TARGET}:8443/"]
        if route:
            cmd += ["-r", TARGET + "/32"]
        elif port is not None:
            cmd += ["-a", f"203.0.113.{port - REDIR + 16}/32"]
        if port:
            cmd += ["--tcp-port", str(port)]
        tun = background(stack, self.client, log, *cmd, env=env, cgroup=self.cgroup)
        self.tunnel_process = tun
        if route:
            wait_for(lambda: f"dev {dev}" in run("ip", "-n", self.client, "route", "show", TARGET + "/32"),
                     f"tunvless route on {dev}")
        if port:
            self.listen(self.client, f"0.0.0.0:{port}")
        return tun.pid

    def start_tun(self, stack, binary, routing, flow, workers, log, trace=False):
        port = REDIR if routing == "kernel" else None
        pid = self.start_process(stack, binary, flow, workers, log, trace, "vl", port, True)
        if port:
            self.redirect(True)
            stack.callback(self.redirect, False)
        return [pid]

    def https(self, size, direction, upload=None, output=None, rate=None):
        opts = ["--output", str(output or "/dev/null")]
        if direction == "upload":
            opts += ["--upload-file", str(upload)]
            if rate:
                opts += ["--header", "Expect: 100-continue"]
        if rate:
            opts += ["--limit-rate", rate]
        report = in_ns(self.client, "curl", "--silent", "--show-error", "--fail", "--noproxy", "*",
                       "--http1.1", "--tlsv1.3", "--cacert", self.cert,
                       "--resolve", f"{MASK}:8443:{TARGET}", "--max-time", str(self.args.timeout),
                       "--write-out", "%{size_upload} %{size_download} %{time_total}",
                       *opts, f"https://{MASK}:8443/?bytes={size}", timeout=self.args.timeout + 5)
        up, down, seconds = report.split()
        up, down = int(up), int(down)
        if direction == "upload":
            expected = upload.stat().st_size
            if up != expected or output.read_text() != self.digests[upload]:
                raise RuntimeError("HTTPS upload size or origin digest mismatch")
            down = 0
        elif down != size:
            raise RuntimeError(f"HTTPS downloaded {down} of {size} bytes")
        return up, down, float(seconds)

    def https_bulk(self, direction, streams, folder, body=None, rate=None):
        body = body or self.body
        size = body.stat().st_size
        directions = {"download": ["download"], "upload": ["upload"],
                      "duplex": ["download", "upload"]}[direction]
        jobs = directions * streams
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            result = list(pool.map(lambda item: self.https(size, item[1], body, folder / f"reply-{item[0]}"
                                                           if item[1] == "upload" else None, rate),
                                   enumerate(jobs)))
        if getattr(self.args, "concurrent_probes", False) and body == self.body:
            (folder / "bulk-stream-times.json").write_text(json.dumps([
                {"direction": direction, "bytes": up + down, "seconds": seconds}
                for direction, (up, down, seconds) in zip(jobs, result)
            ]))
        return sum(r[0] for r in result), sum(r[1] for r in result)

    def concurrent_requests(self, stopped):
        observations = []
        while not stopped.is_set():
            started = time.monotonic()
            error = None
            try:
                duration = self.https(1, "download")[2]
            except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                duration = None
                error = str(exc)
            observations.append((started, time.monotonic(), duration, error))
            stopped.wait(0.025)
        return observations

    def short_requests(self, count, streams):
        with ThreadPoolExecutor(max_workers=streams) as pool:
            samples = list(pool.map(lambda _: self.https(1, "download")[2], range(count)))
        return samples

    def iperf(self, direction, streams, seconds, folder, warm, port=IPERF_PORT, suffix=""):
        options = {"download": ["-R"], "upload": [], "duplex": ["--bidir"]}[direction]
        cmd = ["ip", "netns", "exec", self.client, "iperf3", "-J", "-c", TARGET,
               "-p", str(port), "-P", str(streams), "-t", str(seconds), *options]
        udp_rate = getattr(self.args, "iperf_udp_rate", None)
        tcp_window = getattr(self.args, "iperf_tcp_window", None)
        if udp_rate:
            cmd += ["-u", "-b", udp_rate, "-l", "1200"]
        if tcp_window:
            cmd += ["-w", tcp_window]
        name = f"{'warm-' if warm else ''}iperf{suffix}"
        path = folder / f"{name}.json"
        log = folder / f"{name}.log"
        try:
            proc = subprocess.run(cmd, text=True, capture_output=True, timeout=self.args.timeout + seconds)
        except subprocess.TimeoutExpired as error:
            # TimeoutExpired carries bytes even with text=True.
            path.write_bytes(error.stdout or b"")
            log.write_bytes(error.stderr or b"")
            raise RuntimeError(f"iperf3 timed out after {error.timeout}s, see {path}") from error
        path.write_text(proc.stdout)
        if proc.stderr:
            log.write_text(proc.stderr)
        try:
            result = checked_iperf(json.loads(proc.stdout), direction)
            proc.check_returncode()
        except (ValueError, KeyError, subprocess.CalledProcessError) as error:
            raise RuntimeError(f"iperf3 failed (exit {proc.returncode}), see {path}: {error}") from error
        return result

    def workload(self, workload, direction, streams, folder, warm=False):
        if workload == "iperf":
            duration = self.args.warmup if warm else self.args.duration
            if direction == "duplex" and self.args.iperf_duplex == "split":
                with ThreadPoolExecutor(max_workers=2) as pool:
                    upload = pool.submit(self.iperf, "upload", streams, duration, folder, warm,
                                         IPERF_PORT, "-upload")
                    download = pool.submit(self.iperf, "download", streams, duration, folder, warm,
                                           IPERF_DOWNLOAD_PORT, "-download")
                    return upload.result()[0], download.result()[1], None
            up, down = self.iperf(direction, streams, duration, folder, warm)
            return up, down, None
        if workload == "short":
            samples = self.short_requests(max(streams, self.args.requests if not warm else streams), streams)
            return 0, len(samples), samples
        up, down = self.https_bulk(direction, streams, folder)
        return up, down, None

    def check_redirects(self, counters, expected, workers):
        if sum(counters.values()) < expected:
            raise RuntimeError(f"kernelTcp redirects {counters}, expected at least {expected}")

    def verify_mode(self, label, binary, routing, flow, workers, folder):
        with ExitStack() as stack:
            log = folder / "trace.log"
            self.start_tun(stack, binary, routing, flow, workers, log, trace=True)
            streams = workers if self.layout != "single" else 1
            # Force distinct application writes after the direct handoff.
            # Timing runs use unpaced connections on a fresh process.
            self.https_bulk("duplex", streams, folder, self.check_body, rate="4m")
            patterns = self.args.require_log.get(label, [])
            trace = log.read_text()
            # A burst can leave no payload after the direct handoff. Try fresh
            # probe streams if the first transfer completed without a marker.
            for _ in range(2):
                if all(pattern.search(trace) for pattern in patterns):
                    break
                self.https_bulk("duplex", streams, folder, self.check_body, rate="4m")
                trace = log.read_text()
            for pattern in patterns:
                if not pattern.search(trace):
                    raise RuntimeError(f"{label} lacks activation evidence {pattern.pattern!r} in {log}")
            observed = {side: f"{side} switched to direct copy" in trace
                        for side in ("client", "server")}
            if any(value != (flow == "vision") for value in observed.values()):
                raise RuntimeError(f"unexpected Vision transitions in {log}: {observed}")
            if routing == "kernel":
                self.check_redirects(self.redirected(), 2 * streams, workers)
            return observed

    def trial(self, label, binary, routing, flow, workers, profile, workload, direction, streams,
              repetition, traced, idle):
        folder = self.folder / "-".join(map(str, (label, routing, flow, workers, profile, workload,
                                                  direction, streams, idle, repetition, int(traced))))
        folder.mkdir()
        self.variant_env = self.args.build_env.get(label, {})
        with ExitStack() as stack:
            self.start_server(stack, flow)
            if workload == "iperf":
                self.start_iperf(stack, folder, direction)
            self.shape_line(profile)
            # Verify transitions on separate connections with trace logging disabled for timing.
            observed = self.verify_mode(label, binary, routing, flow, workers, folder)
            if self.args.cgroup_root is not None:
                self.cgroup = stack.enter_context(process_cgroup(self.args.cgroup_root))
                stack.callback(setattr, self, "cgroup", None)
            log = folder / "tun.log"
            pids = self.start_tun(stack, binary, routing, flow, workers, log)
            if idle:
                held = folder / "idle.log"
                holder = background(stack, self.client, held, sys.executable, BENCH / "hold-https.py",
                                    TARGET, MASK, self.cert, str(idle))
                def ready():
                    if holder.poll() is not None:
                        raise RuntimeError(f"idle clients failed, see {held}")
                    return f"holding {idle}" in held.read_text()
                wait_for(ready, f"{idle} idle HTTPS connections", timeout=self.args.timeout)
            if not self.args.fresh_timing:
                self.workload(workload, direction, streams, folder, warm=True)
            tracer = None
            if traced:
                tracer = subprocess.Popen(["strace", "-f", "-c", "-o", str(folder / "strace.txt"),
                                           *itertools.chain.from_iterable(("-p", str(pid)) for pid in pids)],
                                          stderr=subprocess.DEVNULL)
                stack.callback(stop, tracer, signal.SIGINT)
                wait_for(lambda: all(re.search(r"^TracerPid:\s+[1-9]", Path(
                    f"/proc/{pid}/status").read_text(), re.M) for pid in pids), "strace attachment")
            pair_seed = getattr(self.args, "netem_pair_seed", None)
            if pair_seed is not None and PROFILES[profile][1]:
                # Give each paired trial a fresh packet sequence after trace preflight.
                for side, dev in enumerate(("brc0", "brs0")):
                    shape(self.router, dev, profile, pair_seed + 2 * repetition + side)
            net_before = self.network_counters()
            redirect_before = self.redirected() if routing == "kernel" else {}
            before = snapshot(pids)
            probe = ResourceSampler(self.cgroup, pids) if self.cgroup is not None else nullcontext()
            with ExitStack() as overlap:
                stopped = Event()
                pending = None
                if getattr(self.args, "concurrent_probes", False):
                    pool = overlap.enter_context(ThreadPoolExecutor(max_workers=1))
                    overlap.callback(stopped.set)
                    pending = pool.submit(self.concurrent_requests, stopped)
                with probe as sampler:
                    started = time.monotonic()
                    up, down, samples = self.workload(workload, direction, streams, folder)
                    ended = time.monotonic()
                    elapsed = ended - started
                stopped.set()
                after = snapshot(pids)
            concurrent = None
            if pending:
                concurrent = [
                    {"offset_s": start - started, "elapsed_s": duration, "error": error,
                     "completed_before_bulk_end": finish <= ended}
                    for start, finish, duration, error in pending.result()
                    if started <= start < ended
                ]
            if idle and holder.poll() is not None:
                raise RuntimeError(f"idle holder exited during workload, see {held}")
            net_after = self.network_counters()
            syscall_count = None
            if tracer:
                stop(tracer, signal.SIGINT)
                report = (folder / "strace.txt").read_text()
                syscall_count = strace_calls(report)
            redirect_after = self.redirected() if routing == "kernel" else {}
            redirect_chains = {chain: count - redirect_before.get(chain, 0)
                               for chain, count in redirect_after.items()}
            redirects = sum(redirect_chains.values()) if routing == "kernel" else None
            if routing == "kernel":
                expected = len(samples) if workload == "short" else streams * (2 if direction == "duplex" else 1)
                if workload == "iperf":
                    # iperf3 opens one control connection per client.
                    expected += 2 if direction == "duplex" and self.args.iperf_duplex == "split" else 1
                self.check_redirects(redirect_chains, expected, workers)
            after_latency = None
            if samples is None and self.args.latency_samples:
                samples = self.short_requests(self.args.latency_samples, 1)
                if getattr(self.args, "concurrent_probes", False):
                    after_latency = self.network_counters()
            splice = None
            if self.variant_env.get("STEER_VISION_SPLICE_STATS") == "1":
                stop(self.tunnel_process)
                if self.tunnel_process.returncode != 0:
                    raise RuntimeError(f"tunnel exited unsuccessfully; see {log}")
                counters = re.findall(r"^.*vision-splice-total\[(\d+)\]: tx=(\d+) rx=(\d+) bytes$",
                                      log.read_text(), re.M)
                owners = int(self.variant_env.get("STEER_KERNEL_TCP_WORKERS", "1"))
                if sorted(int(owner) for owner, _, _ in counters) != list(range(owners)):
                    raise RuntimeError(f"expected counters from {owners} owners; see {log}")
                splice = {"tx_bytes": sum(int(tx) for _, tx, _ in counters),
                          "rx_bytes": sum(int(rx) for _, _, rx in counters),
                          "owners": {owner: {"tx_bytes": int(tx), "rx_bytes": int(rx)}
                                     for owner, tx, rx in counters}}
                if self.variant_env.get("STEER_VISION_SPLICE") == "0" and (splice["tx_bytes"] or splice["rx_bytes"]):
                    raise RuntimeError(f"splice bytes with the feature disabled; see {log}")
            user, system, host_system, host_irq, host_softirq, host_busy = (
                (after[key] - before[key]) / HZ
                for key in ("user_ticks", "system_ticks", "host_system_ticks", "host_irq_ticks",
                                      "host_softirq_ticks", "host_busy_ticks"))
            per_thread = {tid: (ticks - before["thread_ticks"].get(tid, 0)) / HZ
                          for tid, ticks in after["thread_ticks"].items()}
            result = dict(build=label, layout=self.layout, routing=routing, flow=flow, workers=workers, profile=profile,
                          workload=workload, direction=direction, streams=streams, idle=idle,
                          iperf_duplex=self.args.iperf_duplex if workload == "iperf" and direction == "duplex"
                          else None,
                          repetition=repetition, traced=traced, vision_https_preflight=observed,
                          requests_per_s=len(samples) / elapsed if workload == "short" else None,
                          cpu_ms_per_request=(user + system) * 1000 / len(samples)
                          if workload == "short" else None,
                          upload_bytes=up, download_bytes=down, seconds=elapsed,
                          upload_mbps=8e-6 * up / elapsed, download_mbps=8e-6 * down / elapsed,
                          process_user_s=user, process_system_s=system,
                          thread_cpu_s=per_thread, main_thread_cpu_s=sum(per_thread[pid] for pid in pids),
                          owner_thread_cpu_s=[per_thread[pid] for pid in pids],
                          cpu_seconds_per_gib=(user + system) * 1024**3 / (up + down)
                          if workload != "short" else None,
                          host_system_s=host_system, host_irq_s=host_irq,
                          host_softirq_s=host_softirq, host_busy_s=host_busy,
                          host_kernel_s=host_system + host_irq + host_softirq,
                          build_env=self.variant_env, vision_splice=splice,
                          client_tcp_retransmits=net_after["client_retransmits"] - net_before["client_retransmits"],
                          server_tcp_retransmits=net_after["server_retransmits"] - net_before["server_retransmits"],
                          network_before=net_before, network_after=net_after, network_after_latency=after_latency,
                          rss_before_kib=before["rss_kib"], rss_after_kib=after["rss_kib"],
                          peak_rss_kib=after["peak_rss_kib"], fds_before=before["fds"],
                          fds_after=after["fds"], threads=after["threads"], redirects=redirects,
                          redirect_chains=redirect_chains, syscall_count=syscall_count,
                          latency=latency(samples) if samples else None,
                          latency_scope="during-short-workload" if workload == "short" else "after-bulk",
                          expected_path="vision-inner-tls" if flow == "vision" and workload != "iperf"
                          else "reality-encrypted",
                          latency_samples_s=samples, concurrent_requests=concurrent, log_dir=folder.name,
                          resource_samples=sampler.result() if sampler else None)
        with (self.folder / "results.jsonl").open("a") as file:
            file.write(json.dumps(result) + "\n")
        print(json.dumps({key: result[key] for key in
                          ("build", "routing", "flow", "workers", "profile", "workload",
                           "direction", "streams", "idle", "repetition", "download_mbps",
                           "upload_mbps", "cpu_seconds_per_gib", "peak_rss_kib", "traced")}),
              flush=True)


def positive(value):
    value = int(value)
    if value < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return value


def cli(lab_type=Lab):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--build", action="append", required=True, metavar="LABEL=PATH",
                   help="build label (include commit SHA) and path; repeat to compare builds")
    p.add_argument("--output", type=Path, required=True, help="new directory for results and logs")
    p.add_argument("--build-env", action="append", default=[], metavar="LABEL:NAME=VALUE",
                   help="set an experimental STEER option on one build only")
    p.add_argument("--require-log", action="append", default=[], metavar="LABEL=REGEX",
                   help="require a feature marker in a build's untimed Vision preflight")
    p.add_argument("--cgroup-root", type=Path, help="sample kernel memory and peak FDs under this cgroup v2 parent")
    p.add_argument("--xray", default="xray", help="Xray path or command")
    p.add_argument("--routing", nargs="+", choices=lab_type.routing_modes, default=list(lab_type.routing_modes))
    p.add_argument("--flow", nargs="+", choices=("vision", "encrypted"), default=["vision", "encrypted"])
    p.add_argument("--workload", nargs="+", choices=("https", "iperf", "short"),
                   default=["https", "iperf", "short"])
    p.add_argument("--direction", nargs="+", choices=("download", "upload", "duplex"),
                   default=["download", "upload", "duplex"])
    p.add_argument("--profile", nargs="+", choices=PROFILES, default=list(PROFILES))
    p.add_argument("--streams", nargs="+", type=positive, default=[1, 4, 8, 16])
    p.add_argument("--idle", nargs="+", type=int, default=[0], help="established HTTPS connections to hold")
    p.add_argument("--workers", nargs="+", type=int, choices=range(1, 5), default=[1])
    p.add_argument("--cpus", help="optional tunvless CPU affinity, e.g. 2-5")
    p.add_argument("--duration", type=positive, default=15, help="iperf3 duration in seconds")
    p.add_argument("--iperf-duplex", choices=("native", "split"), default="native",
                   help="native --bidir, or simultaneous -R and upload tests on separate ports")
    p.add_argument("--fresh-timing", action="store_true", help="time the first transfer on a fresh process")
    p.add_argument("--warmup", type=positive, default=3, help="separate iperf3 warmup in seconds")
    p.add_argument("--mib", type=positive, default=16, help="MiB per HTTPS transfer")
    p.add_argument("--repeat", type=positive, default=3)
    p.add_argument("--requests", type=positive, default=200, help="requests in short-connection test")
    p.add_argument("--latency-samples", type=int, default=100, help="HTTPS samples after bulk, 0 disables")
    p.add_argument("--concurrent-probes", action="store_true",
                   help="collect short HTTPS requests completed entirely during bulk HTTPS")
    p.add_argument("--timeout", type=positive, default=300)
    p.add_argument("--keep-going", action="store_true", help="retain failed cases and run remaining trials")
    p.add_argument("--netem-pair-seed", type=positive, help="seed fresh loss streams per repetition")
    p.add_argument("--syscalls", action="store_true", help="repeat each trial separately under strace")
    p.add_argument("--iperf-udp-rate", help="iperf3 UDP target bitrate per stream (TUN only)")
    p.add_argument("--iperf-tcp-window", help="iperf3 TCP socket buffer size (TUN only)")
    args = p.parse_args()
    if args.concurrent_probes and args.workload != ["https"]:
        p.error("concurrent latency probes require --workload https")
    if args.iperf_udp_rate and args.iperf_tcp_window:
        p.error("choose either UDP or a TCP socket buffer size")
    if (args.iperf_udp_rate or args.iperf_tcp_window) and (args.routing != ["tun"] or args.workload != ["iperf"]):
        p.error("iperf3 UDP and window trials require --routing tun --workload iperf")
    args.builds = {}
    for spec in args.build:
        label, sep, path = spec.partition("=")
        if not sep or not re.fullmatch(r"[a-zA-Z0-9_.-]+", label) or label in args.builds:
            p.error(f"invalid or duplicate build label: {spec}")
        binary = Path(path).resolve()
        if not binary.is_file() or not os.access(binary, os.X_OK):
            p.error(f"missing executable build: {binary}")
        args.builds[label] = binary
    build_env = {}
    for spec in args.build_env:
        label, _, setting = spec.partition(":")
        name, sep, value = setting.partition("=")
        if label not in args.builds or not sep or name not in EXPERIMENT_OPTIONS:
            p.error(f"invalid build option {spec!r}")
        build_env.setdefault(label, {})[name] = value
    args.build_env = build_env
    require_log = {}
    for spec in args.require_log:
        label, sep, pattern = spec.partition("=")
        if label not in args.builds or not sep or not pattern:
            p.error(f"invalid activation marker {spec!r}")
        try:
            require_log.setdefault(label, []).append(re.compile(pattern, re.M))
        except re.error as error:
            p.error(f"invalid activation marker {spec!r}: {error}")
    args.require_log = require_log
    if any(env.get("STEER_VISION_SPLICE_STATS") == "1" for env in args.build_env.values()):
        if not args.fresh_timing or args.latency_samples or any(args.idle) or lab_type is not Lab:
            p.error("splice totals require fresh timing with no latency probes or idle holders, in one process")
    if args.cgroup_root is not None:
        args.cgroup_root = args.cgroup_root.resolve()
    if any(n < 0 for n in args.idle):
        p.error("--idle cannot be negative")
    if "https" in args.workload:
        slowest = min((PROFILES[profile][2] for profile in args.profile if PROFILES[profile][2]), default=0)
        if slowest and args.mib * 1024**2 * max(args.streams) * 8 / (slowest * 1e6) >= args.timeout:
            p.error("HTTPS cannot finish at the shaped rate within --timeout; increase it or reduce --mib")
    if args.latency_samples < 0:
        p.error("--latency-samples cannot be negative")
    return args


def interrupted(sig, frame):
    raise KeyboardInterrupt


def main(lab_type=Lab):
    args = cli(lab_type)
    if sys.platform != "linux" or os.geteuid() != 0:
        raise RuntimeError("run on Linux as root with TUN and netns available")
    tools = ["ip", "ss", "tc", "nft", "curl", "iperf3", "openssl", "ethtool", "sysctl", args.xray]
    tools += ["strace"] if args.syscalls else []
    tools += ["taskset"] if args.cpus else []
    for tool in tools:
        if not shutil.which(tool):
            raise RuntimeError(f"missing executable: {tool}")
    args.xray = str(Path(shutil.which(args.xray)).resolve())
    args.output = args.output.resolve()
    args.output.mkdir(mode=0o700)
    metadata = dict(kernel=platform.uname()._asdict(), cpuinfo=Path("/proc/cpuinfo").read_text(),
                    tools={tool: run(tool, flag, stderr=subprocess.STDOUT).splitlines()[0]
                           for tool, flag in ((args.xray, "version"), ("iperf3", "--version"),
                                              ("curl", "--version"), ("tc", "-V"))},
                    hz=HZ, argv=sys.argv[1:], profiles=PROFILES,
                    builds={label: {"path": str(binary),
                                    "sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}
                            for label, binary in args.builds.items()})
    (args.output / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
    signal.signal(signal.SIGTERM, interrupted)
    failures = 0
    with ExitStack() as stack:
        lab = lab_type(stack, args, args.output)
        dimensions = itertools.product(args.routing, args.flow, args.workers, args.profile,
                                       args.workload, args.direction, args.streams, args.idle)
        for routing, flow, workers, profile, workload, direction, streams, idle in dimensions:
            if workload == "short" and direction != "download":
                continue
            for repetition in range(1, args.repeat + 1):
                builds = list(args.builds.items())
                if repetition % 2 == 0:
                    builds.reverse()
                for label, binary in builds:
                    modes = (False, True) if args.syscalls else (False,)
                    for traced in modes:
                        try:
                            lab.trial(label, binary, routing, flow, workers, profile, workload,
                                      direction, streams, repetition, traced, idle)
                        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
                            failure = dict(build=label, layout=lab.layout, routing=routing, flow=flow,
                                           workers=workers, profile=profile, workload=workload,
                                           direction=direction, streams=streams, repetition=repetition,
                                           traced=traced, idle=idle, error=str(error))
                            with (args.output / "failures.jsonl").open("a") as file:
                                file.write(json.dumps(failure) + "\n")
                            if not args.keep_going:
                                raise
                            print(json.dumps(failure), file=sys.stderr, flush=True)
                            failures += 1
    if failures:
        raise RuntimeError(f"{failures} trial(s) failed; see {args.output / 'failures.jsonl'}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyboardInterrupt) as error:
        sys.exit(f"reality benchmark failed: {error}")
