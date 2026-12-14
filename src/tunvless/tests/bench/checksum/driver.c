#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

uint32_t csum_add(const unsigned char *, size_t, uint32_t);
uint32_t csum_two_lanes(const unsigned char *, size_t, uint32_t);

typedef uint32_t (*sum_fn)(const unsigned char *, size_t, uint32_t);
static unsigned char data[16396];

static double elapsed(sum_fn fn, size_t length, size_t rounds, uint32_t *check) {
    uint32_t state = 0x18263419;
    uint32_t sum = 0;
    for (size_t i = 0; i < sizeof data; i++) data[i] = (unsigned char)(i ^ (i >> 7));
    clock_t start = clock();
    for (size_t i = 0; i < rounds; i++) {
        state = state * 1664525u + 1013904223u;
        data[(state >> 16) & 127] = (unsigned char)state;
        sum += fn(data + (i & 7), length, 971);
    }
    *check = sum;
    return (double)(clock() - start) / CLOCKS_PER_SEC;
}

static uint32_t byte_reference(const unsigned char *p, size_t size, uint32_t sum) {
    for (size_t i = 0; i < size; i++)
        sum += (uint32_t)p[i] << ((i & 1) ? 0 : 8);
    return sum;
}

int main(int argc, char **argv) {
    for (size_t i = 0; i < sizeof data; i++) data[i] = (unsigned char)(i ^ (i >> 7));
    const size_t lengths[] = {0, 1, 2, 3, 4, 6, 7, 8, 9, 64, 511, 1360, 1499, 16384};
    for (size_t i = 0; i < sizeof lengths / sizeof lengths[0]; i++) {
        size_t length = lengths[i];
        for (size_t offset = 0; offset < 8; offset++) {
            uint32_t expected = byte_reference(data + offset, length, 971);
            if (csum_add(data + offset, length, 971) != expected ||
                csum_two_lanes(data + offset, length, 971) != expected) {
                fprintf(stderr, "checksum differs: length=%zu offset=%zu\n", length, offset);
                return 1;
            }
        }
    }
    puts("112 byte-reference comparisons passed");
    if (argc == 2 && !strcmp(argv[1], "--check-only")) return 0;
    if (argc != 1) return 2;
    const size_t work[] = {64, 1360, 16384};
    for (size_t i = 0; i < sizeof work / sizeof work[0]; i++) {
        size_t length = work[i];
        size_t rounds = 512u * 1024u * 1024u / length;
        for (unsigned repeat = 0; repeat < 5; repeat++) {
            sum_fn methods[] = {csum_add, csum_two_lanes};
            double seconds[2];
            uint32_t check[2];
            for (unsigned j = 0; j < 2; j++) {
                unsigned k = j ^ (repeat & 1);
                seconds[k] = elapsed(methods[k], length, rounds, &check[k]);
            }
            if (check[0] != check[1]) return 2;
            printf("%zu %.6f %.6f\n", length, seconds[0], seconds[1]);
        }
    }
}
