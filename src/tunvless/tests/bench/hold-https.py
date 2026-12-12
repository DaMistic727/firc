"""Hold a fixed number of established TLS/HTTP connections open for the benchmark."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.client import HTTPResponse
import signal
import socket
import ssl
import sys
import threading

address, name, cert, count = sys.argv[1:]
context = ssl.create_default_context(cafile=cert)
done = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: done.set())


def connect(_):
    with ExitStack() as stack:
        raw = stack.enter_context(socket.create_connection((address, 8443), timeout=15))
        tls = stack.enter_context(context.wrap_socket(raw, server_hostname=name))
        tls.sendall(f"GET /?bytes=1 HTTP/1.1\r\nHost: {name}\r\n\r\n".encode())
        with HTTPResponse(tls) as response:
            response.begin()
            if response.status != 200 or len(response.read()) != 1 or response.will_close:
                raise RuntimeError("idle connection did not receive a persistent HTTPS response")
        return tls, stack.pop_all()


with ThreadPoolExecutor(max_workers=8) as pool, ExitStack() as stack:
    for _, peer in pool.map(connect, range(int(count))):
        stack.enter_context(peer)
    print(f"holding {count}", flush=True)
    done.wait()
