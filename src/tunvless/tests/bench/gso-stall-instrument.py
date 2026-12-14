"""Add the same diagnostic-only probes to a pinned tunvless stack.c."""

import argparse
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("stack", type=Path)
parser.add_argument("tls", type=Path)
parser.add_argument("--probe-full-record-read", action="store_true")
parser.add_argument("--probe-kernel-rx-level", action="store_true")
args = parser.parse_args()
source = args.stack.read_text()

def replace(old, new):
    global source
    if source.count(old) != 1:
        raise ValueError(f"{args.stack}: expected one occurrence of {old!r}")
    source = source.replace(old, new, 1)

replace("static int g_stats;",
        """extern __thread uint64_t gso_tls_write_ns, gso_tls_write_max, gso_tls_write_calls;
extern __thread uint64_t gso_tls_rx_poll, gso_tls_rx_ready;
static int g_stats;""")
replace("    uint64_t recv_ns, pkt_ns, tun_read_ns;",
        """    uint64_t recv_ns, pkt_ns, tun_read_ns;
    uint64_t stall_tx_ns, stall_tx_max, stall_tx_calls, stall_tx_slow;
    uint64_t stall_tun_batches, stall_tun_budget;
    uint64_t stall_ready_wakes, stall_upload_bytes;
    uint64_t stall_refused_bytes, stall_ahead_bytes, stall_repeat_bytes;
    uint64_t stall_local_reads, stall_local_bytes, stall_local_empty;
    uint64_t stall_rx_poll, stall_rx_ready;""")
replace('    memset(&g_st, 0, sizeof(g_st));',
        '''    fprintf(stderr, "tunvless[debug] gso-stall[%d]: window_ms=%.2f turns=%llu packets=%llu"
            " batches=%llu budget_hits=%llu tx_calls=%llu tx_wall_ms=%.2f"
            " ready_wakes=%llu upload_bytes=%llu"
            " refused_bytes=%llu ahead_bytes=%llu repeat_bytes=%llu"
            " local_reads=%llu local_bytes=%llu local_empty=%llu"
            " stack_rx_poll=%llu stack_rx_ready=%llu tls_rx_poll=%llu tls_rx_ready=%llu"
            " tx_over_5ms=%llu tx_max_ms=%.2f client_write_ms=%.2f"
            " tls_write_calls=%llu tls_write_wall_ms=%.2f tls_write_max_ms=%.2f\\n",
            g_worker, (double)window_ns / 1e6, (unsigned long long)g_st.iters,
            (unsigned long long)g_st.tun_reads, (unsigned long long)g_st.stall_tun_batches,
            (unsigned long long)g_st.stall_tun_budget, (unsigned long long)g_st.stall_tx_calls,
            (double)g_st.stall_tx_ns / 1e6,
            (unsigned long long)g_st.stall_ready_wakes, (unsigned long long)g_st.stall_upload_bytes,
            (unsigned long long)g_st.stall_refused_bytes, (unsigned long long)g_st.stall_ahead_bytes,
            (unsigned long long)g_st.stall_repeat_bytes,
            (unsigned long long)g_st.stall_local_reads, (unsigned long long)g_st.stall_local_bytes,
            (unsigned long long)g_st.stall_local_empty,
            (unsigned long long)g_st.stall_rx_poll, (unsigned long long)g_st.stall_rx_ready,
            (unsigned long long)gso_tls_rx_poll, (unsigned long long)gso_tls_rx_ready,
            (unsigned long long)g_st.stall_tx_slow,
            (double)g_st.stall_tx_max / 1e6, (double)g_st.tun_write_ns / 1e6,
            (unsigned long long)gso_tls_write_calls, (double)gso_tls_write_ns / 1e6,
            (double)gso_tls_write_max / 1e6);
    gso_tls_write_ns = gso_tls_write_max = gso_tls_write_calls = 0;
    gso_tls_rx_poll = gso_tls_rx_ready = 0;
    memset(&g_st, 0, sizeof(g_st));''')
replace('    int sr = g_dl->ops->send(g_dl->ctx, SESS(c), &c->key, c->is_udp, data, n);',
        '''    uint64_t start = g_stats ? now_ns() : 0;
    int sr = g_dl->ops->send(g_dl->ctx, SESS(c), &c->key, c->is_udp, data, n);
    if (g_stats) {
        uint64_t elapsed = now_ns() - start;
        g_st.stall_tx_calls++;
        if (sr == SEND_OK || sr == SEND_REDIAL_TAKEN) g_st.stall_upload_bytes += n;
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
replace("    int r = epoll_wait(L->ep, L->evs, EVS_MAX, wait_ms);",
        """    int r = epoll_wait(L->ep, L->evs, EVS_MAX, wait_ms);
    if (g_stats && r > 0) g_st.stall_ready_wakes++;""")
replace('            TR("window closed, %u gathered bytes not acknowledged',
        '            if (g_stats) g_st.stall_refused_bytes += g_ls->up.n - off;\n'
        '            TR("window closed, %u gathered bytes not acknowledged')
replace('        TR("window closed, packet not acknowledged',
        '        if (g_stats) g_st.stall_refused_bytes += data_n;\n'
        '        TR("window closed, packet not acknowledged')
replace("    if (k.seq != exp) { c->ack_due = 1; return; }",
        """    if (k.seq != exp) {
        if (g_stats) {
            if ((int32_t)(k.seq - exp) > 0) g_st.stall_ahead_bytes += data_n;
            else g_st.stall_repeat_bytes += data_n;
        }
        c->ack_due = 1;
        return;
    }""")
replace("        ssize_t n = recv(c->cfd, buf, cap, MSG_DONTWAIT);",
        """        ssize_t n = recv(c->cfd, buf, cap, MSG_DONTWAIT);
        if (g_stats) {
            g_st.stall_local_reads++;
            if (n > 0) g_st.stall_local_bytes += (size_t)n;
            else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) g_st.stall_local_empty++;
        }""")
if args.probe_full_record_read:
    replace("""        size_t cap = EARLY_CAP - c->early_n;
        if (cap > UP_MAX) cap = UP_MAX;
        long room = conn_room(c);""",
            """        long room = conn_room(c);
        size_t cap = c->sent_any && room == INT32_MAX ? 16384 : EARLY_CAP - c->early_n;
        if (cap > UP_MAX) cap = UP_MAX;""")
if args.probe_kernel_rx_level:
    replace("""        if (d->has_data(s)) continue;
        if (c->mux) return;""",
            """        if (d->has_data(s)) continue;
        if (c->mux) return;
        if (c->sock && !c->is_udp &&
            (c->fm_wait == WAIT_WIRE_TAIL || conn_room(c) == INT32_MAX)) return;""")
replace("        if (poll(&sp, 1, 0) <= 0 || !(sp.revents & POLLIN)) return;",
        """        int nready = poll(&sp, 1, 0);
        int readable = nready > 0 && (sp.revents & POLLIN);
        if (g_stats) {
            g_st.stall_rx_poll++;
            if (readable) g_st.stall_rx_ready++;
        }
        if (!readable) return;""")
args.stack.write_text(source)


source = args.tls.read_text()
replace("#include <errno.h>", "#include <errno.h>\n#include <time.h>")
replace('#include "tls13.h"',
        '#include "tls13.h"\n\n__thread uint64_t gso_tls_rx_poll, gso_tls_rx_ready;')
replace("static int send_all(struct tls13 *t, const unsigned char *d, size_t n) {",
        """__thread uint64_t gso_tls_write_ns, gso_tls_write_max, gso_tls_write_calls;

static uint64_t gso_tls_now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

static int send_all(struct tls13 *t, const unsigned char *d, size_t n) {""")
replace("        ssize_t w = write(t->fd, d + sent, n - sent);",
        """        uint64_t before = gso_tls_now();
        ssize_t w = write(t->fd, d + sent, n - sent);
        int write_errno = errno;
        uint64_t elapsed = gso_tls_now() - before;
        gso_tls_write_calls++;
        gso_tls_write_ns += elapsed;
        if (elapsed > gso_tls_write_max) gso_tls_write_max = elapsed;
        errno = write_errno;""")
replace("        int pr = poll(&p, 1, 0);",
        """        int pr = poll(&p, 1, 0);
        gso_tls_rx_poll++;
        if (pr > 0 && (p.revents & POLLIN)) gso_tls_rx_ready++;""")
args.tls.write_text(source)
