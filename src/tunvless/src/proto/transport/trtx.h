#ifndef TUNVLESS_TRTX_H
#define TUNVLESS_TRTX_H

#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>

/* An unmasked TCP stream shares this byte queue between TLS and Vision direct writes. */
#define TR_TX_CAP 65536u

struct tr_tx {
    unsigned char *buf;
    uint32_t cap, head, len;
    unsigned enabled : 1;
    unsigned failed : 1;
};

ssize_t tr_tx_send(struct tr_tx *q, int fd, const void *d, size_t n);

#endif
