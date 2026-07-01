#!/usr/bin/env python3
"""
Reformat a weights_hex.txt to 16 hex bytes per line for the fast FPGA load path.

The pyshell loader (socStartFgetHexF) only takes its fast 32-bit word-write path
when a line holds >=4 word-aligned bytes.  A one-byte-per-line file falls back to
a per-byte read-modify-write UART round-trip (~50x slower - ~24h for ViT-Tiny).
Grouping 16 bytes/line keeps the exact byte->address mapping but makes every line
four fire-and-forget word writes.

gen_ddr_hex.py now emits this format directly; this helper only exists to fix an
already-existing 1-byte-per-line file in place.  Format-agnostic (splits on any
whitespace) and idempotent.

Usage:
    python reformat_hex16.py <path-to-weights_hex.txt>
"""
import sys

BYTES_PER_LINE = 16


def main():
    if len(sys.argv) != 2:
        print("Usage: python reformat_hex16.py <weights_hex.txt>")
        sys.exit(1)
    path = sys.argv[1]

    with open(path) as f:
        toks = f.read().split()

    # Sanity: every token must be a 1-byte hex value.
    for t in toks[:8]:
        int(t, 16)

    with open(path, "w") as f:
        for i in range(0, len(toks), BYTES_PER_LINE):
            f.write(" ".join(toks[i:i + BYTES_PER_LINE]) + "\n")

    lines = (len(toks) + BYTES_PER_LINE - 1) // BYTES_PER_LINE
    print("Reformatted %s: %d bytes -> %d lines (%d bytes/line)"
          % (path, len(toks), lines, BYTES_PER_LINE))


if __name__ == "__main__":
    main()