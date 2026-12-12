"""Model kernelTcp listener sharding with isolated single-loop tunvless processes.

Requires reality.py from the independent REALITY benchmark branch on PYTHONPATH.
"""

import subprocess
import sys

from reality import Lab, REDIR, TARGET, in_ns, main


class ShardedLab(Lab):
    layout = "process-per-listener"

    def start_tun(self, stack, binary, routing, flow, workers, log, trace=False):
        if routing != "kernel":
            raise ValueError("listener sharding requires --routing kernel")
        ports = list(range(REDIR, REDIR + workers))
        pids = [self.start_process(stack, binary, flow, 1, log, trace, f"vl{i}", port, i == 0)
                for i, port in enumerate(ports)]
        chains = "\n".join(f"chain worker{i} {{ counter redirect to :{port}; }}"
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
