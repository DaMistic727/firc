#define _GNU_SOURCE
#include <errno.h>
#include <stdatomic.h>
#include <stdio.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <unistd.h>

#define COUNTERS(X) \
    X(send_calls) X(sendmsg_calls) X(write_calls) X(write_again) X(write_partial) \
    X(epoll_calls) X(epoll_wakes) X(epoll_timeouts) X(epoll_out_events) \
    X(queue_allocs) X(queue_alloc_bytes) X(queue_copy_bytes) X(queue_move_bytes) \
    X(queue_retries)

#define DECLARE(name) static _Atomic unsigned long long name;
COUNTERS(DECLARE)
#define ADD(name, n) atomic_fetch_add_explicit(&name, (n), memory_order_relaxed)

void audit_queue_alloc(size_t bytes) { ADD(queue_allocs, 1); ADD(queue_alloc_bytes, bytes); }
void audit_queue_copy(size_t bytes) { ADD(queue_copy_bytes, bytes); }
void audit_queue_move(size_t bytes) { ADD(queue_move_bytes, bytes); }
void audit_queue_retry(void) { ADD(queue_retries, 1); }

ssize_t __real_send(int, const void *, size_t, int);
ssize_t __real_sendmsg(int, const struct msghdr *, int);
ssize_t __real_write(int, const void *, size_t);
int __real_epoll_wait(int, struct epoll_event *, int, int);
_Noreturn void __real__exit(int);

static ssize_t write_result(ssize_t written, size_t requested) {
    if (written < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) ADD(write_again, 1);
    if (written >= 0 && (size_t)written < requested) ADD(write_partial, 1);
    return written;
}

ssize_t __wrap_send(int fd, const void *buf, size_t len, int flags) {
    ADD(send_calls, 1);
    return write_result(__real_send(fd, buf, len, flags), len);
}

ssize_t __wrap_sendmsg(int fd, const struct msghdr *msg, int flags) {
    ADD(sendmsg_calls, 1);
    size_t len = 0;
    for (size_t i = 0; i < msg->msg_iovlen; i++) len += msg->msg_iov[i].iov_len;
    return write_result(__real_sendmsg(fd, msg, flags), len);
}

ssize_t __wrap_write(int fd, const void *buf, size_t len) {
    ADD(write_calls, 1);
    return write_result(__real_write(fd, buf, len), len);
}

int __wrap_epoll_wait(int fd, struct epoll_event *events, int limit, int timeout) {
    ADD(epoll_calls, 1);
    int ret = __real_epoll_wait(fd, events, limit, timeout);
    if (ret == 0) ADD(epoll_timeouts, 1);
    if (ret <= 0) return ret;
    ADD(epoll_wakes, 1);
    unsigned ready = 0;
    for (int i = 0; i < ret; ++i) ready += !!(events[i].events & EPOLLOUT);
    ADD(epoll_out_events, ready);
    return ret;
}

_Noreturn void __wrap__exit(int code) {
    char line[1024];
    int len = snprintf(line, sizeof line, "QUEUE_AUDIT"
#define FORMAT(name) " " #name "=%llu"
                       COUNTERS(FORMAT) "\n"
#define ARG(name) , atomic_load_explicit(&name, memory_order_relaxed)
                       COUNTERS(ARG));
    if (len > 0 && (size_t)len < sizeof line) __real_write(STDERR_FILENO, line, (size_t)len);
    __real__exit(code);
}
