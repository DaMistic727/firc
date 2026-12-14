"""Extract the pinned tun.c checksum routine without bringing a TUN device up."""

import argparse
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("tun_source", type=Path)
parser.add_argument("output", type=Path)
args = parser.parse_args()
source = args.tun_source.read_text()
a = source.index("static uint32_t csum_add(const unsigned char *d, size_t n, uint32_t acc) {")
b = source.index("\nstatic uint16_t csum_fin", a)
function = source[a:b].replace("static uint32_t csum_add", "uint32_t csum_add", 1)
args.output.write_text("#include <stdint.h>\n#include <string.h>\n#include <arpa/inet.h>\n" + function)
