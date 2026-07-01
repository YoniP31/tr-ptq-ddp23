#!/usr/bin/env python3
"""
scripts/vit_tiny/gen_ddr_hex.py — Convert weights.bin to the hex format consumed by
ddr_store_from_hex_file() (two lowercase hex digits per byte, one byte per line).

Run AFTER pack_weights.py.

Usage: python3 tools/scripts/vit_tiny/gen_ddr_hex.py [--chunk-bytes N]

Outputs:
  tools/data/vit_tiny/weights_hex.txt

The simulation firmware calls:
    ddr_store_from_hex_file(fid, VIT_WEIGHT_TOTAL_BYTES, DDR_WEIGHT_BASE, 0);
to stream this file into DDR memory at startup.

--chunk-bytes N  (default: all bytes in one file)
  Split output across multiple files weights_hex_000.txt, weights_hex_001.txt …
  each covering at most N bytes. Useful if the simulation file-I/O path has a
  per-file size limit.
"""

import os, sys, argparse

ROOT    = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
IN_BIN  = os.path.join(ROOT, "tools", "data", "vit_tiny", "weights.bin")
OUT_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny")
# The FPGA firmware opens this file as app_src_dir/weights_hex.txt, i.e. the copy
# in the app directory — so write it straight there too (no manual copy needed).
APP_DIR = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "vit_inference")


def gen_hex(chunk_bytes: int = 0) -> None:
    if not os.path.exists(IN_BIN):
        raise FileNotFoundError(
            f"Missing: {IN_BIN}\nRun pack_weights.py first."
        )

    with open(IN_BIN, "rb") as f:
        data = f.read()

    total = len(data)
    print(f"[gen_ddr_hex] Input: {total} B ({total/1e6:.2f} MB)")

    if chunk_bytes <= 0 or chunk_bytes >= total:
        # Single output file — canonical copy + the app-dir copy the app serves.
        for out in (os.path.join(OUT_DIR, "weights_hex.txt"),
                    os.path.join(APP_DIR, "weights_hex.txt")):
            _write_hex(out, data)
            print(f"[gen_ddr_hex] Wrote {out}  ({total} bytes)")
    else:
        n_chunks = (total + chunk_bytes - 1) // chunk_bytes
        for ci in range(n_chunks):
            chunk = data[ci * chunk_bytes : (ci + 1) * chunk_bytes]
            out = os.path.join(OUT_DIR, f"weights_hex_{ci:03d}.txt")
            _write_hex(out, chunk)
            print(f"[gen_ddr_hex] Wrote {out}  ({len(chunk)} bytes)")


def _write_hex(path: str, data: bytes, bytes_per_line: int = 16) -> None:
    # 16 hex bytes per line (space-separated).  The FPGA pyshell loader
    # (socStartFgetHexF) only takes its fast 32-bit word-write path when a line
    # holds >=4 word-aligned bytes; with one byte per line it falls back to a
    # per-byte read-modify-write UART round-trip (~50x slower — ~24h for the
    # full model).  Grouping 16/line keeps the exact byte->address mapping but
    # turns every line into four fire-and-forget word writes.
    with open(path, "w") as f:
        for i in range(0, len(data), bytes_per_line):
            f.write(" ".join(f"{b:02x}" for b in data[i:i + bytes_per_line]) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--chunk-bytes", type=int, default=0,
                        help="Split into chunks of this many bytes (0 = no split)")
    args = parser.parse_args()
    gen_hex(args.chunk_bytes)