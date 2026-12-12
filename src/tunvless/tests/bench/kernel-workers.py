"""Model kernelTcp listener sharding with isolated single-loop tunvless processes.

Requires reality.py from the independent REALITY benchmark branch on PYTHONPATH.
"""

import subprocess
import sys

try:
    from reality import Lab, REDIR, TARGET, in_ns, main
except ModuleNotFoundError as error:
    if error.name != "reality":
        raise
    sys.exit("Set PYTHONPATH to src/tunvless/tests/bench from the P0-1 benchmark checkout.")


if not hasattr(Lab, "check_redirects"):
    sys.exit("This reality.py is too old for the worker experiment. See kernel-workers.md.")


class ShardedLab(Lab):
    layout = "process-per-listener"
    routing_modes = ("kernel",)

    def check_redirects(self, counters, expected, workers):
        super().check_redirects(counters, expected, workers)
        if expected >= workers and len([n for n in counters.values() if n]) != workers:
            raise RuntimeError(f"expected traffic on all {workers} listeners, observed {counters}")

    def start_tun(self, stack, binary, routing, flow, workers, log, trace=False):
        ports = list(range(REDIR, REDIR + workers))
        pids = [self.start_process(stack, binary, flow, 1, log, trace, f"vl{i}", port, i == 0)
                for i, port in enumerate(ports)]
        chains = "\n".join(f"chain worker{i} {{ meta l4proto tcp counter redirect to :{port}; }}"
                           for i, port in enumerate(ports))
        targets = ", ".join(f"{i} : jump worker{i}" for i in range(workers))
        selector = f"numgen inc mod {workers} vmap {{ {targets} }}" if workers > 1 else "jump worker0"
        in_ns(self.client, "nft", "-f", "-", input=f"""
table ip bench {{
    chain out {{
        type nat hook output priority -100; policy accept;
        ip daddr {TARGET} tcp dport {{ 5201, 8443 }} {selector}
    }}
    {chains}
}}""")
        stack.callback(self.redirect, False)
        return pids


if __name__ == "__main__":
    try:
        main(ShardedLab)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyboardInterrupt) as error:
        sys.exit(f"kernelTcp sharding benchmark failed: {error}")
