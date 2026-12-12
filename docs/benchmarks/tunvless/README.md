# VLESS TCP REALITY benchmark

This lab compares builds of the same tunvless program. The client namespace
contains tunvless and the load generators. A forwarding namespace shapes the
path to a local Xray on the server side. HTTPS and iperf3 origins live with Xray.
There are no public endpoints or default routes in the lab. Xray accepts only
the two test destination ports and keys are generated for each invocation.

## Run

Use Linux with root, TUN, network namespaces and netem. Install Python 3.11+,
iproute2, nftables, ethtool, OpenSSL, curl and iperf3 with `--bidir` support.
Strace is needed for syscall-count runs and taskset for optional CPU affinity.
Choose the same compiler flags and dependencies for both binaries. Build the
upstream snapshot first, before editing production sources. Use the same
verified Xray binary throughout. The Linux lab used
[Xray v26.11.9](https://github.com/XTLS/Xray-core/releases/tag/v26.11.9).

```sh
make -C src/tunvless fetch
make -C src/tunvless -j4 CFLAGS_EXTRA=-Werror
sudo python3 src/tunvless/tests/bench/reality.py \
  --xray /absolute/path/to/xray --build 424461c=src/tunvless/out/tunvless \
  --output /tmp/firc-reality-baseline --profile clean --mib 32 --repeat 3
```

Pass a second `--build <commit>=<binary>` to alternate baseline and candidate
in the same invocation. The output directory must be new. For WAN A/B, choose
one or more of `--profile wan loss slow`. Use `--workload https` and
`--workload iperf` to run a narrower matrix. For a sustained session, set
`--workload iperf --duration 300`. For short connections, choose
`--workload short --requests 1000`. Use `--idle 0 128` to test with and without
128 established HTTPS sessions alongside the measured load. Use short runs
for idle scenarios. Baseline tunvless expires quiet connections after 120 s.
The holder watches for closure and fails if a session expires during the trial.
Start with a
small matrix when validating a new lab. On shaped links, choose `--mib` and
`--timeout` for the total payload across simultaneous streams.

| Profile | RTT added | Loss per direction | Rate per direction |
| --- | ---: | ---: | ---: |
| clean | 0 ms | 0% | unlimited |
| wan | 40 ms | 0% | 1,000 Mbit/s |
| loss | 40 ms | 0.1% | 200 Mbit/s |
| slow | 100 ms | 0.5% | 40 Mbit/s |

The shaped profiles disable TSO, GSO and GRO on the veth link ends, so netem
applies loss after segmentation. The TUN device retains whatever offload
tunvless negotiated and reports it at startup. Loss is stochastic. Use
repetitions with unchanged profile parameters. Record CPU affinity and host
load if they are controlled for the benchmark.

## Read the results

```sh
python3 src/tunvless/tests/bench/summary.py /tmp/firc-reality-baseline/results.jsonl \
  --baseline 424461c
python3 -m unittest discover -s src/tunvless/tests/bench -v
```

- `metadata.json` records kernel, CPU, binary SHA-256, tools, arguments and
  profiles. `results.jsonl` contains one row per completed repetition.
  Failures are listed separately in `failures.jsonl`. Use `--keep-going`
  to continue the matrix and still return a failing exit status.
  A separate HTTPS preflight checks Vision's TX and RX Direct transitions,
  and checks that kernelTcp passed the NAT redirect. The timed daemon runs
  with tracing disabled.
- HTTPS download checks the body length. HTTPS upload checks the received
  SHA-256 against the source payload. HTTPS duplex uses simultaneous uploads
  and downloads, one connection per direction per requested stream pair.
  iperf3 uses its native bidirectional mode and counts receive bytes on each
  side. Raw iperf3 has no inner TLS and therefore remains in the outer
  REALITY-encrypted path even with Vision configured.
- Each repetition starts a fresh tunvless instance, warms up with a separate
  transfer and measures application payload throughput. CPU per GiB uses the
  sum of user and system CPU time consumed by tunvless. Its system CPU is also
  reported separately. Host system time and softirq are whole-host deltas.
  Client and server TCP retransmit counters cover traffic in their respective
  namespaces. The qdisc snapshots are direction-specific on the forwarding
  hop.
- RSS before and after the transfer and `VmHWM` are process memory. `VmHWM`
  includes startup and warmup. Kernel socket, TUN and pipe memory is outside
  RSS. CPU tick resolution limits the accuracy of very short samples.
- Short-connection latency measures complete HTTPS requests. Those trials
  report request rate and tunvless CPU time per completed request. Bulk cases
  report a separate serial HTTPS probe after the timed transfer, with
  nearest-rank p50, p95 and p99. Keep enough samples for tail estimates.
  `--syscalls` repeats the trial under strace and keeps those counts out
  of the ordinary throughput summary.

The archive allows Linux cloud validation. Run throughput comparisons on
the target SoC with independent load generation before using a result to
estimate router performance. For an AmneziaWG comparison, apply the same
directional shaping and workload on a host with a suitable kernel module
and include kernel CPU and memory in both comparisons.

## Existing coverage

The lab reuses `vision-origin.py` from the Xray interoperability suite. The
existing `bench-tunnel.sh` measures a fake VLESS sender without TLS.
`hy2-speed.sh` compares Hysteria2 across a shaped line. `tests/bench/measure.sh`
samples router CPU around an iperf3 invocation. The repository's DNS benchmark
reports concern resolver and netfilter performance.

The upstream [node speed test](https://github.com/hoaxisr/firc/pull/37) and
[kernelTcp default discussion](https://github.com/hoaxisr/firc/pull/44) cover
different entry points. The active [health-selection PR](https://github.com/hoaxisr/firc/pull/56)
and [bandwidth-selection PR](https://github.com/hoaxisr/firc/pull/57) change
how the software selects nodes, while this lab holds the node fixed.
