#include <arpa/inet.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

uint32_t csum_two_lanes(const unsigned char *d, size_t n, uint32_t acc) {
    uint32_t other = 0;
    size_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint32_t w, v;
        memcpy(&w, d + i, 4);
        memcpy(&v, d + i + 4, 4);
        w = ntohl(w);
        v = ntohl(v);
        acc += (w >> 16) + (w & 0xFFFF);
        other += (v >> 16) + (v & 0xFFFF);
    }
    for (; i + 1 < n; i += 2)
        acc += ((uint32_t)d[i] << 8) | d[i + 1];
    if (n & 1) acc += (uint32_t)d[n - 1] << 8;
    return acc + other;
}
