#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

static ssize_t (*real_write)(int, const void *, size_t);
static ssize_t (*real_send)(int, const void *, size_t, int);
static ssize_t (*real_recv)(int, void *, size_t, int);
static ssize_t (*real_read)(int, void *, size_t);

__attribute__((constructor))
static void init(void) {
    real_write = dlsym(RTLD_NEXT, "write");
    real_send = dlsym(RTLD_NEXT, "send");
    real_read = dlsym(RTLD_NEXT, "read");
    real_recv = dlsym(RTLD_NEXT, "recv");
}

static uint64_t nanos(void) {
    struct timespec time;
    clock_gettime(CLOCK_MONOTONIC, &time);
    return (uint64_t)time.tv_sec * 1000000000 + time.tv_nsec;
}

static void slow(const char *action, int fd, size_t count, ssize_t result,
                 uint64_t started, int error) {
    uint64_t duration = nanos() - started;
    if (duration < 50000000) return;
    int socket_type = 0;
    socklen_t len = sizeof socket_type;
    if (getsockopt(fd, SOL_SOCKET, SO_TYPE, &socket_type, &len) != 0) return;
    char line[256];
    int end = snprintf(line, sizeof line,
                       "socket-stall action=%s tid=%ld fd=%d bytes=%zu result=%zd errno=%d ms=%.3f monotonic_ns=%llu\n",
                       action, syscall(SYS_gettid), fd, count, result, result < 0 ? error : 0,
                       duration / 1e6, (unsigned long long)started);
    real_write(STDERR_FILENO, line, (size_t)end);
}

ssize_t write(int fd, const void *buf, size_t count) {
    if (!real_write) return syscall(SYS_write, fd, buf, count);
    uint64_t start = nanos();
    ssize_t result = real_write(fd, buf, count);
    int error = errno;
    slow("write", fd, count, result, start, error);
    errno = error;
    return result;
}

ssize_t send(int fd, const void *buf, size_t count, int flags) {
    if (!real_send) return syscall(SYS_sendto, fd, buf, count, flags, NULL, 0);
    uint64_t start = nanos();
    ssize_t result = real_send(fd, buf, count, flags);
    int error = errno;
    slow("send", fd, count, result, start, error);
    errno = error;
    return result;
}

ssize_t read(int fd, void *buf, size_t count) {
    if (!real_read) return syscall(SYS_read, fd, buf, count);
    uint64_t start = nanos();
    ssize_t result = real_read(fd, buf, count);
    int error = errno;
    slow("read", fd, count, result, start, error);
    errno = error;
    return result;
}

ssize_t recv(int fd, void *buf, size_t count, int flags) {
    if (!real_recv) return syscall(SYS_recvfrom, fd, buf, count, flags, NULL, NULL);
    uint64_t start = nanos();
    ssize_t result = real_recv(fd, buf, count, flags);
    int error = errno;
    slow("recv", fd, count, result, start, error);
    errno = error;
    return result;
}
