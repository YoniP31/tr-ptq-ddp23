#!/usr/bin/env python3
"""
gen_ddr_sim_mem.py — Convert weights.bin to $readmemh format for sim_psd_ddr_intrfc.v.

Run AFTER pack_weights.py.

DDR bus layout (from ddr2_read_write.v):
  local_wdata[127:0] = soc_ddr_buf[3:0][31:0]  (packed)
    → soc_ddr_buf[0] = bits [31:0]   = bytes  0-3  (little-endian 32-bit word)
    → soc_ddr_buf[1] = bits [63:32]  = bytes  4-7
    → soc_ddr_buf[2] = bits [95:64]  = bytes  8-11
    → soc_ddr_buf[3] = bits [127:96] = bytes 12-15

$readmemh writes leftmost hex digit = MSB (bit 127), so each 128-bit line is:
  byte15 byte14 … byte1 byte0  (full 16-byte reversal)

Output: tools/data/vit_tiny/ddr_sim_mem.hex
Place in: src/ips/pulpenix_sw/apps/vit_inference/ddr_sim_mem.hex
  (accessible at simulation time via app_src_dir/ddr_sim_mem.hex symlink)
"""

import os

ROOT    = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
IN_BIN  = os.path.join(ROOT, "tools", "data", "vit_tiny", "weights.bin")
# Write straight into the vit_inference app dir; the simulator opens it at
# app_src_dir/ddr_sim_mem.hex (a symlink sim.make creates to the app source dir).
APP_DIR = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "vit_inference")
OUT_HEX = os.path.join(APP_DIR, "ddr_sim_mem.hex")

DDR_WORD_BYTES = 16   # 128-bit DDR word


def gen() -> None:
    if not os.path.exists(IN_BIN):
        raise FileNotFoundError(f"Missing: {IN_BIN}\nRun pack_weights.py first.")

    with open(IN_BIN, "rb") as f:
        data = f.read()

    # Pad to multiple of 16 bytes (should already be, but be safe)
    remainder = len(data) % DDR_WORD_BYTES
    if remainder:
        data += b'\x00' * (DDR_WORD_BYTES - remainder)

    n_words = len(data) // DDR_WORD_BYTES
    print(f"[gen_ddr_sim_mem] {len(data)} B → {n_words} 128-bit words")

    # One dummy leading line so data word i lands at mem[i+1].
    #
    # load_from_ddr() pre-increments the DDR address by 16 before the first
    # burst (ddr_addr += 16), so a load of byte address A actually returns
    # mem[A/16 + 1].  store_to_ddr() has the identical pre-increment, so on the
    # FPGA weights.bin word i ends up at mem[i+1] and the load retrieves it.
    # Reproduce that exact placement here by shifting the whole image up by one
    # 16-byte line; otherwise every weight is read one line early (wrong data).
    #
    # NOTE: the PSD DDR sim model (sim_psd_ddr_intrfc.v) indexes mem by the word
    # number (byte address >> 4), so this image is written dense (one line per
    # 128-bit word), not sparse.
    os.makedirs(APP_DIR, exist_ok=True)
    with open(OUT_HEX, "w") as f:
        f.write("0" * (DDR_WORD_BYTES * 2) + "\n")   # mem[0] = dummy (never read)
        for i in range(n_words):
            chunk = data[i * DDR_WORD_BYTES : (i + 1) * DDR_WORD_BYTES]
            # $readmemh MSB-first: byte 15 is leftmost, byte 0 is rightmost
            f.write(''.join(f"{b:02x}" for b in reversed(chunk)) + "\n")

    print(f"[gen_ddr_sim_mem] Wrote {OUT_HEX} ({n_words + 1} lines)")
    print(f"[gen_ddr_sim_mem] Ready for simulation (loaded via app_src_dir/ddr_sim_mem.hex).")


if __name__ == "__main__":
    gen()