"""Add the same diagnostic-only probes to a pinned tunvless stack.c."""

import argparse
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("stack", type=Path)
args = parser.parse_args()
source = args.stack.read_text()

def replace(old, new):
    global source
    if source.count(old) != 1:
        raise ValueError(f"{args.stack}: expected one occurrence of {old!r}")
    source = source.replace(old, new, 1)

replace("    uint64_t recv_ns, pkt_ns, tun_read_ns;",
        """    uint64_t recv_ns, pkt_ns, tun_read_ns;
    uint64_t stall_tx_ns, stall_tx_max, stall_tx_calls, stall_tx_slow;
    uint64_t stall_tun_batches, stall_tun_budget;""")
replace('    memset(&g_st, 0, sizeof(g_st));',
        '''    fprintf(stderr, "tunvless[debug] gso-stall[%d]: window_ms=%.2f turns=%llu packets=%llu"
            " batches=%llu budget_hits=%llu tx_calls=%llu tx_wall_ms=%.2f"
            " tx_over_5ms=%llu tx_max_ms=%.2f client_write_ms=%.2f\\n",
            g_worker, (double)window_ns / 1e6, (unsigned long long)g_st.iters,
            (unsigned long long)g_st.tun_reads, (unsigned long long)g_st.stall_tun_batches,
            (unsigned long long)g_st.stall_tun_budget, (unsigned long long)g_st.stall_tx_calls,
            (double)g_st.stall_tx_ns / 1e6, (unsigned long long)g_st.stall_tx_slow,
            (double)g_st.stall_tx_max / 1e6, (double)g_st.tun_write_ns / 1e6);
    memset(&g_st, 0, sizeof(g_st));''')
replace('    int sr = g_dl->ops->send(g_dl->ctx, SESS(c), &c->key, c->is_udp, data, n);',
        '''    uint64_t start = g_stats ? now_ns() : 0;
    int sr = g_dl->ops->send(g_dl->ctx, SESS(c), &c->key, c->is_udp, data, n);
    if (g_stats) {
        uint64_t elapsed = now_ns() - start;
        g_st.stall_tx_calls++;
        g_st.stall_tx_ns += elapsed;
        if (elapsed > g_st.stall_tx_max) g_st.stall_tx_max = elapsed;
        if (elapsed >= 5000000) g_st.stall_tx_slow++;
    }''')
replace('        g_tun_backlog = k == TUN_DRAIN_MAX;',
        '''        g_tun_backlog = k == TUN_DRAIN_MAX;
        if (g_stats) {
            g_st.stall_tun_batches++;
            if (g_tun_backlog) g_st.stall_tun_budget++;
        }''')
args.stack.write_text(source)
