#define _GNU_SOURCE
#include "unit.h"
#include "../src/proto/vless/vldial.c"

static void fnv_gid(const unsigned char *in, size_t n, unsigned char gid[8]) {
    uint64_t h = 1469598103934665603ULL;
    for (size_t i = 0; i < n; i++) { h ^= in[i]; h *= 1099511628211ULL; }
    h ^= h >> 32;
    for (int i = 0; i < 8; i++) gid[i] = (unsigned char)(h >> (56 - 8 * i));
}

static struct flow_key key6(unsigned char first, unsigned char last) {
    struct flow_key k;
    memset(&k, 0, sizeof k);
    k.v6 = 1;
    k.proto = 17;
    k.src.b[0] = first;
    k.src.b[1] = 0x0d;
    k.src.b[15] = last;
    k.dst.b[0] = 0x20; k.dst.b[1] = 0x01; k.dst.b[2] = 0x0d; k.dst.b[3] = 0xb8;
    k.dst.b[15] = 0x07;
    k.sport = 5000;
    k.dport = 443;
    return k;
}

struct received_datagram {
    const unsigned char *data;
    size_t len;
    int count;
};

static int receive_datagram(void *arg, const unsigned char *data, size_t len) {
    struct received_datagram *r = arg;
    r->data = data;
    r->len = len;
    r->count++;
    return 0;
}

static void test_datagram_storage(void) {
    const unsigned char udp[] = {0, 3, 'a', 'b', 'c'};
    const unsigned char xudp[] = {0, 4, 0, 0, 2, 1, 0, 3, 'a', 'b', 'c'};
    struct vl_sess sess = {0};
    struct received_datagram r = {0};

    check("whole UDP return", 0, udp_downstream(&sess, udp, sizeof udp, receive_datagram, &r));
    check("whole UDP emitted", 1, r.count);
    check("whole UDP borrows record storage", 1, r.data == udp + 2);
    check_mem("whole UDP bytes", "abc", r.data, r.len);

    check("whole XUDP return", 0, xudp_downstream(&sess, xudp, sizeof xudp, receive_datagram, &r));
    check("whole XUDP emitted", 2, r.count);
    check("whole XUDP borrows record storage", 1, r.data == xudp + 8);
    check_mem("whole XUDP bytes", "abc", r.data, r.len);

    check("partial UDP head", 0, udp_downstream(&sess, udp, 3, receive_datagram, &r));
    check("partial UDP waits", 2, r.count);
    check("partial UDP tail", 0, udp_downstream(&sess, udp + 3, 2, receive_datagram, &r));
    check("partial UDP emitted", 3, r.count);
    check_mem("partial UDP reassembled", "abc", r.data, r.len);

    check("partial XUDP head", 0, xudp_downstream(&sess, xudp, 9, receive_datagram, &r));
    check("partial XUDP waits", 3, r.count);
    check("partial XUDP tail", 0, xudp_downstream(&sess, xudp + 9, 2, receive_datagram, &r));
    check("partial XUDP emitted", 4, r.count);
    check_mem("partial XUDP reassembled", "abc", r.data, r.len);

    unsigned char keepalive[sizeof xudp];
    memcpy(keepalive, xudp, sizeof keepalive);
    keepalive[4] = 4;
    check("XUDP keepalive", 0, xudp_downstream(&sess, keepalive, sizeof keepalive, receive_datagram, &r));
    check("XUDP keepalive discarded", 4, r.count);
}

int main(void) {
    static const unsigned char dg[5] = { 0, 3, 'a', 'b', 'c' };
    unsigned char out[128];
    unsigned char a[8], b[8], want[8];
    struct flow_key k6 = key6(0xfd, 1);
    struct flow_key k4;
    memset(&k4, 0, sizeof k4);
    k4.proto = 17;
    k4.src.b[0] = 192; k4.src.b[1] = 0; k4.src.b[2] = 2; k4.src.b[3] = 1;
    k4.dst.b[0] = 198; k4.dst.b[1] = 51; k4.dst.b[2] = 100; k4.dst.b[3] = 7;
    k4.sport = 5000;
    k4.dport = 443;

    size_t n = xudp_frames(&k6, 1, dg, sizeof dg, out, sizeof out);
    check("v6 New frame: total length", 2 + 32 + 2 + 3, (long)n);
    check_hex("v6 New frame: meta before the GlobalID",
              "0020" "0000" "010102" "01bb" "03" "20010db8000000000000000000000007", out, 26);
    check_hex("v6 New frame: datagram after the GlobalID", "0003616263", out + 34, 5);

    xudp_gid(&k6, want);
    check_mem("v6 New frame: GlobalID is the key's", want, out + 26, 8);

    n = xudp_frames(&k4, 1, dg, sizeof dg, out, sizeof out);
    check("v4 New frame: total length unchanged", 2 + 20 + 2 + 3, (long)n);
    check_hex("v4 New frame: meta before the GlobalID",
              "0014" "0000" "010102" "01bb" "01" "c6336407", out, 14);
    check_hex("v4 New frame: datagram after the GlobalID", "0003616263", out + 14 + 8, 5);

    unsigned char in4[16 + 6], in6[16 + 16 + 2];
    memcpy(in4, g_xudp_key, 16);
    memcpy(in4 + 16, k4.src.b, 4);
    in4[20] = 5000 >> 8; in4[21] = 5000 & 0xff;
    fnv_gid(in4, sizeof in4, want);
    xudp_gid(&k4, a);
    check_mem("v4 GlobalID: key, 4 source bytes, source port", want, a, 8);

    memcpy(in6, g_xudp_key, 16);
    memcpy(in6 + 16, k6.src.b, 16);
    in6[32] = 5000 >> 8; in6[33] = 5000 & 0xff;
    fnv_gid(in6, sizeof in6, want);
    xudp_gid(&k6, a);
    check_mem("v6 GlobalID: key, 16 source bytes, source port", want, a, 8);

    static const unsigned char pos[] = { 0, 4, 8, 15 };
    for (size_t i = 0; i < sizeof pos; i++) {
        struct flow_key o = k6;
        char what[64];
        o.src.b[pos[i]] ^= 0x80;
        xudp_gid(&k6, a);
        xudp_gid(&o, b);
        snprintf(what, sizeof what, "v6 GlobalID differs when source byte %u differs", pos[i]);
        check(what, 1, memcmp(a, b, 8) != 0);
    }

    struct flow_key o = k6;
    o.sport++;
    xudp_gid(&k6, a);
    xudp_gid(&o, b);
    check("v6 GlobalID differs when the source port differs", 1, memcmp(a, b, 8) != 0);

    struct flow_key m = k4;
    memset(m.src.b + 4, 0, 12);
    m.v6 = 1;
    xudp_gid(&k4, a);
    xudp_gid(&m, b);
    check("v4 and v6 keys with the same first 4 bytes differ", 1, memcmp(a, b, 8) != 0);

    test_datagram_storage();
    return unit_done("xudpmatch");
}
