#!/usr/bin/env python3
"""Measure a standalone Linux TCP relay, with payload and half-close checks."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
import platform
import random
import resource
import selectors
import socket
import struct
import subprocess
import time


def tcp_pair(stack, bufsize):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        outside = stack.enter_context(socket.create_connection(listener.getsockname()))
        inside = stack.enter_context(listener.accept()[0])
    for sock in (inside, outside):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    if bufsize:
        inside.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, bufsize)
        outside.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, bufsize)
    return outside, inside


class Endpoint:
    def __init__(self, sock, block, outgoing, expected):
        self.sock, self.block = sock, memoryview(block)
        self.outgoing, self.expected = outgoing, expected
        self.sent, self.received = 0, 0
        self.finish, self.eof = False, False
        self.digest = hashlib.sha256()

    def interests(self, reads):
        return ((selectors.EVENT_READ if reads and not self.eof else 0) |
                (selectors.EVENT_WRITE if not self.finish else 0))

    def event(self, ready, verify):
        if ready & selectors.EVENT_WRITE:
            if self.sent < self.outgoing:
                off = self.sent % len(self.block)
                try:
                    self.sent += self.sock.send(self.block[off:off + self.outgoing - self.sent])
                except BlockingIOError:
                    pass
            if self.sent == self.outgoing:
                self.sock.shutdown(socket.SHUT_WR)
                self.finish = True
        if ready & selectors.EVENT_READ:
            try:
                buf = self.sock.recv(65536)
            except BlockingIOError:
                return
            if not buf:
                if self.received != self.expected:
                    raise RuntimeError(f"received FIN at {self.received} / {self.expected} bytes")
                self.eof = True
            else:
                self.received += len(buf)
                if self.received > self.expected:
                    raise RuntimeError("relay delivered excess bytes")
                if verify:
                    self.digest.update(buf)


def expected(block, size):
    digest = hashlib.sha256()
    full, tail = divmod(size, len(block))
    for _ in range(full):
        digest.update(block)
    digest.update(block[:tail])
    return digest.digest()


def run(args, mode, repetition):
    with ExitStack() as stack:
        sel = stack.enter_context(selectors.DefaultSelector())
        endpoints, relay = [], []
        for i in range(args.flows):
            a, ai = tcp_pair(stack, args.sockbuf)
            b, bi = tcp_pair(stack, args.sockbuf)
            relay += [ai, bi]
            gen = random.Random(i)
            up, down = gen.randbytes(65536), gen.randbytes(65536)
            outgoing = args.size
            returning = args.size if args.duplex else 0
            endpoints.append((Endpoint(a, up, outgoing, returning),
                              expected(down, returning) if args.verify else None))
            endpoints.append((Endpoint(b, down, returning, outgoing),
                              expected(up, outgoing) if args.verify else None))
        fds = tuple(sock.fileno() for sock in relay)
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        proc = stack.enter_context(subprocess.Popen(
            [args.relay, mode, str(args.pipe_size), *map(str, fds)], pass_fds=fds,
            stdout=subprocess.PIPE, text=True))
        def terminate():
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        stack.callback(terminate)
        for sock in relay:
            sock.close()
        with selectors.DefaultSelector() as startup:
            startup.register(proc.stdout, selectors.EVENT_READ)
            if not startup.select(10) or proc.stdout.readline().strip() != "ready":
                raise RuntimeError("relay failed to register its sockets")
        driver_start = time.process_time()
        start = time.monotonic()
        observed_fds = 0
        try:
            if args.reset:
                # An abortive client close must produce an error, never a successful EOF.
                endpoint = endpoints[0][0]
                endpoint.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                         struct.pack("ii", 1, 0))
                endpoint.sock.close()
                if proc.wait(timeout=5) != 3:
                    raise RuntimeError("relay did not report ECONNRESET")
                return dict(mode=mode, repetition=repetition, reset=True)
            until = start + args.timeout
            read_at = start + args.stall_ms / 1000
            sampling_at = start
            active = [endpoint for endpoint, _ in endpoints]
            while active:
                now = time.monotonic()
                if now >= until:
                    raise TimeoutError("relay stalled")
                if now >= sampling_at and proc.poll() is None:
                    try:
                        observed_fds = max(observed_fds, len(os.listdir(f"/proc/{proc.pid}/fd")))
                    except FileNotFoundError:
                        pass
                    sampling_at = now + 0.05
                for endpoint in active:
                    mask = endpoint.interests(now >= read_at)
                    key = sel.get_map().get(endpoint.sock.fileno())
                    if key is None and mask:
                        sel.register(endpoint.sock, mask, endpoint)
                    elif key is not None and not mask:
                        sel.unregister(endpoint.sock)
                    elif key is not None and mask != key.events:
                        sel.modify(endpoint.sock, mask, endpoint)
                for key, ready in sel.select(0.01):
                    key.data.event(ready, args.verify)
                    if key.data.eof and key.data.finish:
                        sel.unregister(key.fileobj)
                active = [endpoint for endpoint in active if not (endpoint.eof and endpoint.finish)]
            elapsed = time.monotonic() - start
            driver_cpu = time.process_time() - driver_start
            if proc.wait(timeout=5):
                raise RuntimeError("relay process failed")
        finally:
            terminate()
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        if args.verify and any(endpoint.digest.digest() != digest for endpoint, digest in endpoints):
            raise RuntimeError("payload digest mismatch")
        user, system = after.ru_utime - before.ru_utime, after.ru_stime - before.ru_stime
        nbytes = sum(endpoint.received for endpoint, _ in endpoints)
        counters = json.loads(proc.stdout.readline())
        expected_spliced = nbytes if mode == "splice" else 0
        if counters["spliced_bytes"] != expected_spliced or counters["copied_bytes"] != nbytes - expected_spliced:
            raise RuntimeError(f"mismatched relay path or byte counts: {counters}")
        if args.stall_ms and args.sockbuf and not counters["dest_eagain"]:
            raise RuntimeError(f"test did not exercise destination backpressure: {counters}")
        return dict(mode=mode, repetition=repetition, flows=args.flows, duplex=args.duplex,
                    stalled_ms=args.stall_ms, pipe_size=args.pipe_size, verified=args.verify,
                    bytes=nbytes, seconds=elapsed, mbps=nbytes * 8e-6 / elapsed,
                    relay_user_s=user, relay_system_s=system,
                    relay_cpu_s_per_gib=(user + system) * 1024**3 / nbytes,
                    relay_fds_sample_max=observed_fds, driver_cpu_s=driver_cpu, counters=counters,
                    machine=platform.machine(),
                    kernel=platform.release())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("relay", help="path to compiled splice-relay.c executable")
    parser.add_argument("--size", type=int, default=128 * 1024**2, help="bytes per direction per flow")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--flows", type=int, default=1)
    parser.add_argument("--duplex", action="store_true")
    parser.add_argument("--stall-ms", type=int, default=0, help="hold both receiving sides at start")
    parser.add_argument("--sockbuf", type=int, default=0, help="force kernel split writes")
    parser.add_argument("--pipe-size", type=int, default=0, help="request a capacity, 0 keeps kernel default")
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--verify", action="store_true", help="verify the payload digests")
    parser.add_argument("--reset", action="store_true", help="check abortive close fails the relay")
    args = parser.parse_args()
    if min(args.size, args.flows, args.repeat, args.timeout) < 1:
        parser.error("size, flows, repeat and timeout must be positive")
    for repetition in range(1, args.repeat + 1):
        order = ["buffered", "splice"]
        if repetition % 2 == 0:
            order.reverse()
        for mode in order:
            print(json.dumps(run(args, mode, repetition)), flush=True)


if __name__ == "__main__":
    main()
