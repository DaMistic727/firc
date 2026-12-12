/* A Linux-only relay for tests/bench/splice.py. It receives already connected TCP
 * sockets from the driver. This isolates the relay from accept, connect and TLS. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <unistd.h>

#define BLOCK 16384
#define BUDGET (16 * BLOCK)
#define EVENTS 128

struct leg {
    int pipe[2];
    unsigned char *buf;
    size_t off, count;
    int capacity;
    bool eof, copying;
};

struct flow {
    int fd[2];
    uint32_t armed[2];
    struct leg out[2];
};

static int pipe_size;
static struct {
    uint64_t spliced, copied, fallbacks, source_waits, dest_waits, partial_writes, pipes;
    size_t capacity, peak_capacity, fds, peak_fds;
    int min_capacity, max_capacity;
} stats;

static void pipe_release(struct leg *leg) {
    close(leg->pipe[0]);
    close(leg->pipe[1]);
    leg->pipe[0] = leg->pipe[1] = -1;
    stats.capacity -= (size_t)leg->capacity;
    stats.fds -= 2;
}

static int pipe_open(struct leg *leg) {
    if (pipe2(leg->pipe, O_CLOEXEC | O_NONBLOCK) < 0) {
        stats.fallbacks++;
        leg->copying = true;
        return 0;
    }
    stats.fds += 2;
    if (stats.fds > stats.peak_fds) stats.peak_fds = stats.fds;
    if (pipe_size && fcntl(leg->pipe[0], F_SETPIPE_SZ, pipe_size) < 0) return -1;
    int capacity = fcntl(leg->pipe[0], F_GETPIPE_SZ);
    if (capacity < 0) return -1;
    leg->capacity = capacity;
    stats.pipes++;
    stats.capacity += (size_t)capacity;
    if (stats.capacity > stats.peak_capacity) stats.peak_capacity = stats.capacity;
    if (!stats.min_capacity || capacity < stats.min_capacity) stats.min_capacity = capacity;
    if (capacity > stats.max_capacity) stats.max_capacity = capacity;
    return 0;
}

/* Fall back only if the source splice is unsupported and the pipe is empty.
 * A subsequent error with bytes in the pipe must never cause a socket reread. */
static ssize_t pull(struct leg *leg, int fd, size_t cap) {
    if (!leg->copying && leg->pipe[0] < 0 && pipe_open(leg) < 0) return -1;
    if (!leg->copying) {
        ssize_t got = splice(fd, NULL, leg->pipe[1], NULL, cap, SPLICE_F_NONBLOCK);
        if (got >= 0 || (errno != EINVAL && errno != ENOSYS && errno != EOPNOTSUPP)) return got;
        pipe_release(leg);
        stats.fallbacks++;
        leg->copying = true;
    }
    if (!leg->buf) {
        leg->buf = malloc(BLOCK);
        if (!leg->buf) return -1;
    }
    return recv(fd, leg->buf, cap < BLOCK ? cap : BLOCK, MSG_DONTWAIT);
}

static ssize_t push(const struct leg *leg, int fd, size_t cap) {
    size_t n = leg->count < cap ? leg->count : cap;
    if (!leg->copying)
        return splice(leg->pipe[0], NULL, fd, NULL, n, SPLICE_F_NONBLOCK);
    return send(fd, leg->buf + leg->off, n, MSG_DONTWAIT | MSG_NOSIGNAL);
}

static int pump(struct flow *flow, unsigned from) {
    struct leg *leg = &flow->out[from];
    int src = flow->fd[from], dst = flow->fd[from ^ 1];
    size_t sent = 0;
    while (!leg->eof && sent < BUDGET) {
        if (!leg->count) {
            ssize_t n = pull(leg, src, BUDGET - sent);
            if (n < 0 && errno == EINTR) continue;
            if (n < 0 && errno == EAGAIN) {
                stats.source_waits++;
                return 0;
            }
            if (n < 0) return -1;
            if (!n) {
                leg->eof = true;
                return shutdown(dst, SHUT_WR);
            }
            leg->count = (size_t)n;
            leg->off = 0;
        }
        ssize_t n = push(leg, dst, BUDGET - sent);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && errno == EAGAIN) {
            stats.dest_waits++;
            return 0;
        }
        if (n < 0) return -1;
        if (!n) {
            errno = EIO;
            return -1;
        }
        if ((size_t)n < leg->count && (size_t)n < BUDGET - sent) stats.partial_writes++;
        if (leg->copying) stats.copied += (uint64_t)n;
        else stats.spliced += (uint64_t)n;
        leg->off += (size_t)n;
        leg->count -= (size_t)n;
        sent += (size_t)n;
    }
    return 0;
}

static int arm(int ep, struct flow *flow, unsigned index, unsigned side) {
    const struct leg *from = &flow->out[side];
    const struct leg *to = &flow->out[side ^ 1];
    uint32_t events = (!from->eof && !from->count ? EPOLLIN : 0u) |
                      (to->count ? EPOLLOUT : 0u);
    uint32_t before = flow->armed[side];
    if (events == before) return 0;
    int op = !before ? EPOLL_CTL_ADD : !events ? EPOLL_CTL_DEL : EPOLL_CTL_MOD;
    struct epoll_event event = { .events = events, .data.u32 = 2 * index + side };
    if (epoll_ctl(ep, op, flow->fd[side], &event) < 0) return -1;
    flow->armed[side] = events;
    return 0;
}

static void release(struct flow *flow) {
    for (unsigned side = 0; side < 2; side++) {
        struct leg *leg = &flow->out[side];
        close(flow->fd[side]);
        stats.fds--;
        flow->fd[side] = -1;
        if (leg->pipe[0] >= 0) pipe_release(leg);
        free(leg->buf);
    }
}

static int relay(int ep, struct flow *flows, unsigned remaining) {
    struct epoll_event events[EVENTS];
    while (remaining) {
        int n = epoll_wait(ep, events, EVENTS, 30000);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) return -1;
        if (n == 0) {
            errno = ETIMEDOUT;
            return -1;
        }
        for (int i = 0; i < n; i++) {
            unsigned index = events[i].data.u32 / 2, side = events[i].data.u32 % 2;
            struct flow *flow = &flows[index];
            uint32_t ready = events[i].events & flow->armed[side];
            if (flow->fd[side] < 0) continue;
            if (events[i].events & EPOLLERR) {
                socklen_t len = sizeof(errno);
                int sockerr = 0;
                if (getsockopt(flow->fd[side], SOL_SOCKET, SO_ERROR, &sockerr, &len) < 0) return -1;
                if (sockerr) {
                    errno = sockerr;
                    return -1;
                }
            }
            if (events[i].events & EPOLLHUP) ready |= flow->armed[side];
            if ((ready & EPOLLIN) && pump(flow, side) < 0) return -1;
            if ((ready & EPOLLOUT) && pump(flow, side ^ 1) < 0) return -1;
            if (flow->out[0].eof && flow->out[1].eof) {
                release(flow);
                remaining--;
            } else if (arm(ep, flow, index, 0) < 0 || arm(ep, flow, index, 1) < 0) {
                return -1;
            }
        }
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 5 || argc % 2 == 0 ||
        (strcmp(argv[1], "buffered") && strcmp(argv[1], "splice"))) return 2;
    pipe_size = atoi(argv[2]);
    signal(SIGPIPE, SIG_IGN);
    unsigned count = (unsigned)(argc - 3) / 2;
    struct flow *flows = calloc(count, sizeof(*flows));
    if (!flows) return 1;
    int ep = epoll_create1(EPOLL_CLOEXEC);
    if (ep < 0) return 1;
    for (unsigned i = 0; i < count; i++) {
        struct flow *flow = &flows[i];
        for (unsigned side = 0; side < 2; side++) {
            int fd = atoi(argv[3 + i * 2 + side]);
            struct leg *leg = &flow->out[side];
            leg->copying = !strcmp(argv[1], "buffered");
            leg->pipe[0] = leg->pipe[1] = -1;
            flow->fd[side] = fd;
            int flags = fcntl(fd, F_GETFL);
            if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0 || arm(ep, flow, i, side) < 0) {
                perror("register relay socket");
                return 1;
            }
        }
    }
    stats.fds = stats.peak_fds = 2 * (size_t)count + 1;   /* sockets and epoll */
    puts("ready");
    fflush(stdout);
    int rc = relay(ep, flows, count), error = errno;
    if (rc) perror("relay");
    for (unsigned i = 0; i < count; i++)
        if (flows[i].fd[0] >= 0) release(&flows[i]);
    close(ep);
    free(flows);
    if (rc) return error == ECONNRESET ? 3 : 1;
    printf("{\"spliced_bytes\":%" PRIu64 ",\"copied_bytes\":%" PRIu64
           ",\"fallbacks\":%" PRIu64 ",\"source_eagain\":%" PRIu64 ",\"dest_eagain\":%" PRIu64
           ",\"partial_writes\":%" PRIu64 ",\"pipes_opened\":%" PRIu64
           ",\"min_pipe_capacity\":%d,\"max_pipe_capacity\":%d,\"peak_pipe_capacity\":%zu,\"peak_relay_fds\":%zu,\"remaining_relay_fds\":%zu}\n",
           stats.spliced, stats.copied, stats.fallbacks, stats.source_waits, stats.dest_waits,
           stats.partial_writes, stats.pipes, stats.min_capacity, stats.max_capacity, stats.peak_capacity, stats.peak_fds, stats.fds - 1);
    return 0;
}
