/*
 * Isolate write scheduling under backpressure. An eventfd simulates unrelated
 * ready work each turn and the peer drains the socket once per 32 turns.
 */
#include <assert.h>
#include <errno.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/socket.h>
#include <unistd.h>

#define RECORD_SIZE 16384
#define PAUSE_TURNS 32
#define RECORDS 256
#define TARGET_BYTES ((size_t)RECORD_SIZE * RECORDS)

struct sample {
    unsigned turns, unrelated, writable, attempts, again, partial;
    size_t sent, received;
};

static void drain_peer(int fd, struct sample *sample) {
    unsigned char buf[RECORD_SIZE];
    for (;;) {
        ssize_t n = recv(fd, buf, sizeof(buf), MSG_DONTWAIT);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) return;
        assert(n > 0);
        for (ssize_t i = 0; i < n; i++)
            assert(buf[i] == (unsigned char)((sample->received + (size_t)i) % RECORD_SIZE % 251));
        sample->received += (size_t)n;
    }
}

static struct sample compare(bool event_credit) {
    int sockets[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, sockets) == 0);
    int sndbuf = 4096;
    assert(setsockopt(sockets[0], SOL_SOCKET, SO_SNDBUF, &sndbuf, sizeof(sndbuf)) == 0);
    int wake = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    int ep = epoll_create1(EPOLL_CLOEXEC);
    assert(wake >= 0 && ep >= 0);
    struct epoll_event unrelated = {.events = EPOLLIN, .data.u32 = 1};
    struct epoll_event writable = {.events = EPOLLOUT, .data.u32 = 2};
    assert(epoll_ctl(ep, EPOLL_CTL_ADD, wake, &unrelated) == 0);
    unsigned char record[RECORD_SIZE];
    for (size_t i = 0; i < sizeof(record); i++) record[i] = (unsigned char)(i % 251);
    bool blocked = false;
    bool armed = false;
    struct sample result = {0};

    while (result.received < TARGET_BYTES) {
        assert(++result.turns <= RECORDS * PAUSE_TURNS * 8);
        if (result.turns % PAUSE_TURNS == 0) drain_peer(sockets[1], &result);

        uint64_t value = 1;
        assert(write(wake, &value, sizeof(value)) == (ssize_t)sizeof(value));
        struct epoll_event events[2];
        int ready = epoll_wait(ep, events, 2, 0);
        assert(ready > 0);
        for (int i = 0; i < ready; i++) {
            if (events[i].data.u32 == 1) {
                assert(read(wake, &value, sizeof(value)) == (ssize_t)sizeof(value));
                result.unrelated++;
            } else {
                result.writable++;
                blocked = false;
            }
        }

        if (result.sent < TARGET_BYTES && (!event_credit || !blocked)) {
            size_t offset = result.sent % RECORD_SIZE;
            size_t len = RECORD_SIZE - offset;
            ssize_t n = send(sockets[0], record + offset, len, MSG_DONTWAIT | MSG_NOSIGNAL);
            result.attempts++;
            if (n < 0) {
                assert(errno == EAGAIN || errno == EWOULDBLOCK);
                result.again++;
                blocked = true;
            } else {
                assert(n > 0 && (size_t)n <= len);
                result.sent += (size_t)n;
                blocked = (size_t)n < len;
                if (blocked) result.partial++;
            }
        }
        if (armed != blocked) {
            assert(epoll_ctl(ep, blocked ? EPOLL_CTL_ADD : EPOLL_CTL_DEL, sockets[0], &writable) == 0);
            armed = blocked;
        }
    }

    assert(result.sent == TARGET_BYTES && result.received == TARGET_BYTES);
    assert(result.turns == result.unrelated && result.partial > 0);
    close(ep);
    close(wake);
    close(sockets[0]);
    close(sockets[1]);
    return result;
}

static void print_sample(const char *model, struct sample s) {
    printf("%s bytes=%zu turns=%u unrelated=%u ready=%u send=%u eagain=%u partial=%u\n",
           model, s.received, s.turns, s.unrelated, s.writable, s.attempts, s.again, s.partial);
}

int main(void) {
    struct sample eager = compare(false);
    struct sample credit = compare(true);
    print_sample("retry-on-any-turn", eager);
    print_sample("write-credit-on-epollout", credit);
    assert(eager.again > 0 && credit.again == 0);
    assert(eager.turns == credit.turns && eager.attempts > credit.attempts);
}
