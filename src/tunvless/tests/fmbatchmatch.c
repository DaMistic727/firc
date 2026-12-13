/* A datagram socket exposes the boundaries of individual drain syscalls. */
#include "unit.h"
#include "../src/proto/transport/fmlink.c"


int main(void) {
    int fd[2];
    if (socketpair(AF_UNIX, SOCK_DGRAM, 0, fd) != 0) return 1;
    struct fm_link link = {0};
    int next_ms;
    unsigned char received[8];

    check("queue first payload", 0, enqueue(&link, (const unsigned char *)"abc", 3, 0));
    check("queue second payload", 0, enqueue(&link, (const unsigned char *)"def", 3, 0));
    check("drain queued identity payloads", 0, fm_kick(&link, fd[0], 0, &next_ms));
    ssize_t n = recv(fd[1], received, sizeof received, MSG_DONTWAIT);
    check("one write delivers both queued payloads", 6, n);
    if (n == 6) check_mem("the queued bytes stay ordered", "abcdef", received, 6);
    check("no second write", -1, recv(fd[1], received, sizeof received, MSG_DONTWAIT));
    q_release(&link);
    close(fd[0]);
    close(fd[1]);
    return unit_done("fmbatchmatch");
}
