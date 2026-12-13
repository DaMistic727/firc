/* Test framing and ownership independently of the wolfCrypt vectors. */
#include "unit.h"

static unsigned copies;
static void *count_move(void *out, const void *in, size_t n) {
    copies++;
    return memmove(out, in, n);
}

#define memmove count_move
#include "../src/proto/tls/tls13.c"
#undef memmove

int sc_aead_seal(struct sc_aead *k, const unsigned char nonce[12],
                 const void *aad, size_t aad_n, unsigned char *buf, size_t n,
                 unsigned char tag[16]) {
    (void)k;
    (void)nonce;
    (void)aad;
    (void)aad_n;
    for (size_t i = 0; i < n; i++) buf[i] ^= 0x80;
    memset(tag, 0x5a, 16);
    return 0;
}

int main(void) {
    struct tls13 ordinary = { .ready = 1, .wr.ctx_ready = 1 };
    struct tls13 prepared = { .ready = 1, .wr.ctx_ready = 1 };
    unsigned char expected[64], record[64];
    size_t expected_n = 0, record_n = 0;
    memcpy(record + 5, "abc", 3);
    check("ordinary seal", 0, tls13_seal(&ordinary, (const unsigned char *)"abc", 3,
                                        expected, sizeof expected, &expected_n));
    copies = 0;
    check("prepositioned seal", 0, tls13_seal(&prepared, record + 5, 3,
                                             record, sizeof record, &record_n));
    check("prepositioned payload needs no copy", 0, copies);
    check("same record length", 25, (long)record_n);
    if (expected_n == 25 && record_n == 25)
        check_mem("same wire bytes", expected, record, record_n);
    check("sequence advances once", 1, (long)prepared.wr_seq);
    return unit_done("tlstxmatch");
}
