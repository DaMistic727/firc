"""Add counters to a disposable worktree for a diagnostic build."""
import argparse
from pathlib import Path


def instrument(path, anchors):
    source = path.read_text()
    declarations = """
extern void audit_queue_alloc(size_t bytes);
extern void audit_queue_copy(size_t bytes);
extern void audit_queue_move(size_t bytes);
extern void audit_queue_retry(void);
"""
    for anchor, counter in anchors:
        if source.count(anchor) != 1:
            raise ValueError(f"{path}: expected one occurrence of {anchor!r}")
        source = source.replace(anchor, counter + anchor)
    header = '#include "transport.h"\n'
    if source.count(header) != 1:
        raise ValueError(f"{path}: expected one transport.h include")
    path.write_text(source.replace(header, header + declarations))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("variant", choices=("DUPLEX", "IDENTITY"))
    args = parser.parse_args()
    base = args.source / "src/proto/transport"
    if args.variant == "DUPLEX":
        instrument(base / "fmlink.c", (
            ("    *buf = nb;", "    audit_queue_alloc(c * el);\n"),
            ("        memmove(*buf,", "        audit_queue_move(len * el);\n"),
            ("    memcpy(l->qd + l->qd_head + l->qd_len,", "    audit_queue_copy(n);\n"),
            ("        int rc = send_once(fd,", "        audit_queue_retry();\n"),
        ))
    else:
        instrument(base / "transport.c", (
            ("    if (q->len) {\n        size_t first = tx_head_len(q);", "    audit_queue_alloc(cap);\n"),
            ("        memcpy(buf, q->buf + q->head,", "        audit_queue_move(q->len);\n"),
            ("    memcpy(q->buf + at, data,", "    audit_queue_copy(left);\n"),
            ("    ssize_t sent = tx_try(fd, q->buf + q->head,", "    audit_queue_retry();\n"),
        ))


if __name__ == "__main__":
    main()
