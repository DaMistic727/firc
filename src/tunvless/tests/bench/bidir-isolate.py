#!/usr/bin/env python3
"""Compare native iperf3 bidir through local TCP and VLESS paths."""

import argparse
from contextlib import ExitStack
import importlib.util
import itertools
import json
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid


PATHS = ("direct", "xray-tcp", "xray-vless", "xray-reality", "xray-vision",
         "tun-encrypted", "tun-vision", "kernel-encrypted", "kernel-vision")
SOURCE_PORT = 35201
OUTER_PORT = 18443
COVER_PORT = 8443
ORIGIN_PORT = 5201
MASK = "mask.firc.test"
SID = "0123456789abcdef"


def capture(*command):
    return subprocess.check_output(command, text=True, timeout=15)


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def background(stack, prefix, log, *argv, env=None):
    with log.open("wb") as file:
        proc = subprocess.Popen([*prefix, *argv], stdout=file, stderr=file, env=env)
    stack.callback(stop, proc)
    return proc


def local_listening(address, log, proc, ns=None):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"process exited {proc.returncode}, see {log}")
        if ns:
            output = capture("ip", "netns", "exec", ns, "ss", "-ltn")
            if f"{address[0]}:{address[1]}" in output:
                return
        else:
            # On macOS inspect listeners without making a dummy iperf connection.
            if sys.platform == "darwin":
                proc_listen = subprocess.run(
                    ["lsof", "-a", "-p", str(proc.pid), f"-iTCP:{address[1]}", "-sTCP:LISTEN"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
                if proc_listen.returncode == 0:
                    return
            elif f"{address[0]}:{address[1]}" in capture("ss", "-ltn"):
                return
        time.sleep(0.05)
    raise RuntimeError(f"{address} did not listen, see {log}")


def start_listening(stack, ns, log, listening, *argv):
    proc = background(stack, ["ip", "netns", "exec", ns] if ns else [], log, *argv)
    local_listening(listening, log, proc, ns)
    return proc


def launch_xray(stack, ns, folder, xray, role, address, config):
    cfg = folder / f"{role}.json"
    cfg.write_text(json.dumps(config))
    start_listening(stack, ns, folder / f"{role}.log", address, xray, "run", "-c", cfg)


def xray_path(stack, client, server, client_ip, server_ip, target_ip,
              folder, args, path, credential, private, public):
    # Dokodemo-door provides a plain TCP entry point to unmodified iperf3.
    entry = {
        "listen": client_ip, "port": SOURCE_PORT, "protocol": "dokodemo-door",
        "settings": {"address": target_ip, "port": ORIGIN_PORT, "network": "tcp"},
    }
    log = {"loglevel": args.xray_log}
    freedom = {"protocol": "freedom"}
    reality = path in ("xray-reality", "xray-vision")
    user = {"id": credential}
    if path == "xray-vision":
        user["flow"] = "xtls-rprx-vision"
    forward = freedom
    if path in ("xray-vless", "xray-reality", "xray-vision"):
        server_stream = {"network": "tcp"}
        client_stream = {"network": "tcp"}
        if reality:
            server_stream.update(security="reality", realitySettings={
                "dest": f"{server_ip}:{COVER_PORT}", "xver": 0, "serverNames": [MASK],
                "privateKey": private, "shortIds": [SID],
            })
            client_stream.update(security="reality", realitySettings={
                "serverName": MASK, "fingerprint": "chrome", "password": public, "shortId": SID,
            })
        incoming = {
            "listen": server_ip, "port": OUTER_PORT, "protocol": "vless",
            "streamSettings": server_stream,
            "settings": {"clients": [user], "decryption": "none"},
        }
        restricted = {"protocol": "freedom", "settings": {"finalRules": [
            {"action": "allow", "network": "tcp", "ip": [target_ip], "port": str(ORIGIN_PORT)},
            {"action": "block", "delay": 0},
        ]}}
        launch_xray(stack, server, folder, args.xray, "xray-server", (server_ip, OUTER_PORT),
                    {"log": log, "inbounds": [incoming], "outbounds": [restricted]})
        forward = {
            "protocol": "vless", "streamSettings": client_stream,
            "settings": {"vnext": [{
                "address": server_ip, "port": OUTER_PORT,
                "users": [dict(user, encryption="none")],
            }]},
        }
    launch_xray(stack, client, folder, args.xray, "xray-client", (client_ip, SOURCE_PORT),
                {"log": log, "inbounds": [entry], "outbounds": [forward]})
    return client_ip, SOURCE_PORT


def trial(stack, args, folder, path, streams, repetition):
    folder.mkdir()
    client = server = None
    target_ip = server_ip = client_ip = "127.0.0.1"
    if args.fixture:
        lab = args.fixture.Lab(stack, args, folder)
        client, server = lab.client, lab.server
        client_ip, server_ip, target_ip = args.fixture.CLIENT, args.fixture.SERVER, args.fixture.TARGET
        if not path.startswith(("tun-", "kernel-")):
            args.fixture.run("ip", "-n", client, "route", "add", f"{target_ip}/32", "via", "10.93.0.1")
            args.fixture.run("ip", "-n", lab.router, "route", "add", f"{target_ip}/32", "via", server_ip)
        credential, private, public = lab.uuid, lab.private, lab.public
    elif path in ("xray-reality", "xray-vision"):
        cert, key = folder / "test.pem", folder / "test.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
                        "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                        "-keyout", key, "-out", cert, "-subj", f"/CN={MASK}"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=15)
        start_listening(stack, None, folder / "cover.log", (server_ip, COVER_PORT),
                        "openssl", "s_server", "-accept", f"{server_ip}:{COVER_PORT}",
                        "-cert", cert, "-key", key, "-tls1_3", "-alpn", "h2,http/1.1", "-www", "-quiet")
        keys = capture(args.xray, "x25519")
        private = re.search(r"^PrivateKey:\s+(\S+)", keys, re.M)[1]
        public = re.search(r"^(?:PublicKey|Password(?: \(PublicKey\))?):\s+(\S+)", keys, re.M)[1]
        credential = str(uuid.uuid4())
    else:
        credential, private, public = str(uuid.uuid4()), None, None
    server_command = [args.iperf, "-s", "-B", target_ip, "-p", str(ORIGIN_PORT), "--forceflush"]
    start_listening(stack, server, folder / "iperf-server.log", (target_ip, ORIGIN_PORT), *server_command)
    dest, port = target_ip, ORIGIN_PORT
    if path.startswith("xray-"):
        dest, port = xray_path(stack, client, server, client_ip, server_ip, target_ip,
                              folder, args, path, credential, private, public)
    if path.startswith(("tun-", "kernel-")):
        route, flow = path.split("-", 1)
        lab.start_server(stack, flow)
        lab.start_tun(stack, args.tunvless, route, flow, 1, folder / "tun.log", trace=args.tun_trace)
    cmd = ["ip", "netns", "exec", client] if client else []
    cmd += [args.iperf, "-J", "-c", dest, "-p", str(port),
            "-P", str(streams), "-t", str(args.duration), "--bidir"]
    if args.bitrate:
        cmd += ["-b", args.bitrate]
    started = time.monotonic()
    with (folder / "iperf-client.json").open("w") as out, (folder / "iperf-client.log").open("w") as err:
        try:
            proc = subprocess.run(cmd, stdout=out, stderr=err, timeout=args.timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            rc = 124
    result = dict(path=path, streams=streams, repetition=repetition, exit=rc,
                  seconds=round(time.monotonic() - started, 3))
    try:
        log = json.loads((folder / "iperf-client.json").read_text())
        if "error" in log:
            result["error"] = log["error"]
        result["interval_bytes"] = [[i[k]["bytes"] for k in ("sum", "sum_bidir_reverse")]
                                    for i in log.get("intervals", [])]
        for direction, key in (("up", "sum_received"), ("down", "sum_received_bidir_reverse")):
            result[f"{direction}_bytes"] = log.get("end", {}).get(key, {}).get("bytes")
    except (ValueError, KeyError) as error:
        result["parse_error"] = str(error)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--xray", default="xray")
    parser.add_argument("--iperf", default="iperf3")
    parser.add_argument("--reality-py", type=Path, help="use the same three Linux namespaces as the benchmark")
    parser.add_argument("--tunvless", type=Path)
    parser.add_argument("--path", choices=PATHS, nargs="+", default=PATHS[:5])
    parser.add_argument("--streams", nargs="+", type=int, default=[1, 4, 8, 16])
    parser.add_argument("--duration", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=20, help="total iperf process deadline")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--bitrate", help="iperf -b value applied independently to each data socket")
    parser.add_argument("--xray-log", default="warning")
    parser.add_argument("--tun-trace", action="store_true")
    args = parser.parse_args()
    args.xray = shutil.which(args.xray)
    args.iperf = shutil.which(args.iperf)
    if not args.xray or not args.iperf:
        parser.error("Xray and iperf3 must be executable")
    args.out = args.out.resolve()
    args.out.mkdir()
    args.fixture = None
    if args.reality_py:
        spec = importlib.util.spec_from_file_location("reality", args.reality_py.resolve())
        args.fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(args.fixture)
        args.mib, args.iperf_duplex, args.workload, args.direction, args.cpus = (
            1, "native", ["iperf"], ["duplex"], None)
    if any(path.startswith(("tun-", "kernel-")) for path in args.path):
        if not args.fixture or not args.tunvless:
            parser.error("tunvless paths require --reality-py and --tunvless")
        args.tunvless = args.tunvless.resolve()
    results = args.out / "results.jsonl"
    for repetition, streams, path in itertools.product(range(1, args.repeat + 1), args.streams, args.path):
        folder = args.out / f"{repetition:02d}-{streams:02d}-{path}"
        try:
            with ExitStack() as stack:
                row = trial(stack, args, folder, path, streams, repetition)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            row = dict(path=path, streams=streams, repetition=repetition, fixture_error=str(error))
        line = json.dumps(row)
        print(line, flush=True)
        with results.open("a") as out:
            print(line, file=out)


if __name__ == "__main__":
    main()
