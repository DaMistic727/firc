/* Exercise record framing over a real blocking stream socket. Only the interrupt
 * is injected, so the test is independent of signal delivery and scheduling. */
#include <poll.h>
#include <errno.h>
#include "unit.h"

static unsigned poll_calls;
static int interrupt_recv;

static int count_poll(struct pollfd *fds, nfds_t n, int timeout) {
    poll_calls++;
    return poll(fds, n, timeout);
}

static ssize_t test_recv(int fd, void *buf, size_t n, int flags) {
    if (interrupt_recv) {
        interrupt_recv = 0;
        errno = EINTR;
        return -1;
    }
    return recv(fd, buf, n, flags);
}

#define poll count_poll
#define recv test_recv
#include "../src/proto/tls/tls13.c"
#undef recv
#undef poll

/* The focused fixture never installs a mask. */
int fm_pending_any(const struct fm_link *l) { (void)l; return 0; }
ssize_t fm_recv(struct fm_link *l, int fd, void *buf, size_t n, int flags, int direct) {
    (void)l;
    (void)direct;
    return recv(fd, buf, n, flags);
}

int main(void) {
    int fd[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, fd) != 0) return 1;
    struct tls13 t = { .fd = fd[0] };
    const unsigned char record[] = {0x17, 3, 3, 0, 3, 'a', 'b', 'c'};
    unsigned char type, *body;
    size_t body_n;

    check("empty socket does not block", TLS13_EAGAIN, read_record(&t, &type, &body, &body_n, 0));
    if (write(fd[1], record, 6) != 6) return 1;
    check("partial record remains buffered", TLS13_EAGAIN, read_record(&t, &type, &body, &body_n, 0));
    if (write(fd[1], record + 6, 2) != 2) return 1;
    interrupt_recv = 1;
    int rc = read_record(&t, &type, &body, &body_n, 0);
    check("record completes after EINTR", 0, rc);
    check("EINTR injected during fill", 0, interrupt_recv);
    if (!rc) {
        check("record type", 0x17, type);
        check("record length", 3, (long)body_n);
        check_mem("record payload", "abc", body, 3);
    }
    if (shutdown(fd[1], SHUT_WR) != 0) return 1;
    check("peer half-close reports EOF", TLS13_ECLOSED, read_record(&t, &type, &body, &body_n, 0));
    check("identity TLS reads require no poll", 0, poll_calls);
    close(fd[0]);
    close(fd[1]);
    return unit_done("tlsiomatch");
}
