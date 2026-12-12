"""Hold a fixed number of established TLS/HTTP connections open for the benchmark."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.client import HTTPResponse
import selectors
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
    watcher = stack.enter_context(selectors.DefaultSelector())
    for tls, peer in pool.map(connect, range(int(count))):
        stack.enter_context(peer)
        tls.setblocking(False)
        watcher.register(tls, selectors.EVENT_READ)
    print(f"holding {count}", flush=True)
    while not done.is_set():
        for key, _ in watcher.select(0.1):
            try:
                key.fileobj.recv(1)
            except ssl.SSLWantReadError:
                continue
            raise RuntimeError("an idle HTTPS connection stopped being idle or closed")
