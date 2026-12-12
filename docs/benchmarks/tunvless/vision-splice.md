# Vision direct TCP splice experiment

Source snapshot [424461c](https://github.com/hoaxisr/firc/tree/424461c1606d60e802f41e719d76be9e5d1bff8c).

## Boundaries in the current data path

- With `kernelTcp`, `stack.c` accepts a NAT-redirected client socket. The upload
  starts in `sock_read` and passes through `upstream_send` into the dialer. The
  download goes through `drain_conn_reads`, `downstream_pump`, VLESS delivery and
  `emit_sock`. A partial client write is queued in `c->rtx` until `sock_flush`.
  Even in Vision direct mode those socket legs copy payload via userspace. TUN
  mode has no accepted client TCP socket to splice.
- For upload, `vl_send` enables TX direct only after sending the terminal Vision
  frame. `c->early` must be empty and any transport output must have reached the
  socket before a relay can bypass the dialer. For download, `vl_deliver` parses
  the VLESS response and the Vision command, including all content and padding
  of the Direct frame. `tr_link_read` then returns the TLS record-buffer bytes
  via `tls13_take_pending` before it reads the raw socket. Both that tail and
  `c->rtx` must arrive ahead of the first spliced bytes.
- TCP finalmask can transform data even after Vision switches direction.
  `tr_lk_send` and `tr_lk_recv` still use `fm_send` and `fm_recv`, and
  `splice_top` in `fmlink.c` skips only layers marked bypassable. Start with
  unmasked, unframed TCP and exclude VLESS encryption, mux, UDP and other
  transports. Require the exact Vision direction flag and a drained buffer
  before moving that direction. TLS handshake and REALITY verification stay on
  their existing path.
- `trdial.c` currently restores blocking mode on the node socket. Linux
  `SPLICE_F_NONBLOCK` applies to the pipe operations. A relay needs to make
  socket calls nonblocking too, including a partial handoff while the opposite
  direction still uses buffered transport. Treat changing that socket mode as a
  separate correctness problem. See the [Linux splice manual](https://man7.org/linux/man-pages/man2/splice.2.html).

## Experiment

Compile the standalone relay on Linux and run it against preconnected loopback
TCP socket pairs. Both modes use one level-triggered epoll loop. Each direction
can make progress while its reverse leg is backpressured. The pipe holds the
unsent byte count after a short splice. The relay waits for destination
writability while pending data remains. Source FIN is forwarded only after its
leg drains. EINTR retries the actual operation and ECONNRESET fails the trial.

```sh
cd src/tunvless/tests/bench
cc -std=c11 -O2 -Wall -Wextra -Werror -pedantic splice-relay.c -o /tmp/splice-relay
python3 splice.py /tmp/splice-relay --size 268435456 --duplex --repeat 5
python3 splice.py /tmp/splice-relay --size 67108864 --flows 8 --repeat 5
python3 splice.py /tmp/splice-relay --size 262147 --flows 8 --duplex \
  --stall-ms 150 --sockbuf 4096 --verify --repeat 1
python3 splice.py /tmp/splice-relay --size 8193 --flows 128 --duplex --verify --repeat 1
python3 splice.py /tmp/splice-relay --reset --repeat 1
```

The driver checks bytes received, direction-specific payload hashes in stress
mode, exact counts of copied and spliced bytes, clean EOF and reset behavior.
Relay CPU comes from child process rusage. Throughput includes the Python
generator, both TCP legs and any intentional stall. Driver CPU and measured
pipe capacities are recorded to help interpret the comparison. A direction
that silently fell back to copying invalidates a pure splice result.

## Cost and production gate

A pipe per active direction adds two FDs. Two pipes per connection add 4,000
FDs at 1,000 active bidirectional flows. At a 64 KiB pipe capacity that is up
to 125 MiB of nominal queued capacity across 2,000 pipes. Pipe capacity is a
queue limit. Its actual resident kernel memory, socket queues and metadata
are distinct from process RSS. On older Linux the pipe-size default depends
on page size and per-user limits. See the [Linux pipe manual](https://man7.org/linux/man-pages/man7/pipe.7.html).

If an end-to-end router A/B warrants an implementation, start with a bounded
pool of lazy per-worker pipes. Return a pipe when it drains, retaining it
only while the destination is blocked. Run the existing buffered path when
no pipe is available. If pipe-to-socket splice fails as unsupported after
source bytes have entered the pipe, drain those bytes through the buffered
path before reading the socket again. A real error resets only its own
connection. Keep idle, half-close, shutdown, byte accounting and failover
on the owning loop.

Require per-direction Vision transition and coalesced TLS-tail tests, tests
with blocked clients and nodes, mixed transports and failover, descriptor
and pipe pressure, and before/after CPU, speed, latency and kernel memory
on the target kernel before enabling the fast path.
