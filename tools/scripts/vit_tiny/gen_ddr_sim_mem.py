#!/usr/bin/env python3
"""
gen_ddr_sim_mem.py — Convert weights.bin (+ optionally image_hex.txt) to
$readmemh format for sim_psd_ddr_intrfc.v.

Run AFTER pack_weights.py (and, for the image, gen_image.py).

DDR bus layout (from ddr2_read_write.v):
  local_wdata[127:0] = soc_ddr_buf[3:0][31:0]  (packed)
    → soc_ddr_buf[0] = bits [31:0]   = bytes  0-3  (little-endian 32-bit word)
    → soc_ddr_buf[1] = bits [63:32]  = bytes  4-7
    → soc_ddr_buf[2] = bits [95:64]  = bytes  8-11
    → soc_ddr_buf[3] = bits [127:96] = bytes 12-15

$readmemh writes leftmost hex digit = MSB (bit 127), so each 128-bit line is:
  byte15 byte14 … byte1 byte0  (full 16-byte reversal)

Image inclusion: if src/ips/pulpenix_sw/apps/vit_inference/image_hex.txt
exists (written by gen_image.py), its bytes are appended at DDR_ADDR_IMAGE
using a $readmemh `@<line>` directive to jump there (no need to pad the huge
gap between the weight blob and the image region with zero lines). This lets
sim exercise a real image the same way DDR_UART_LOAD does on the FPGA — build
with `INCDIR="-DSIM_PRELOAD_DDR"` (in ADDITION to the existing RTL
`XRUN_FLAGS="+define+...+SIM_PRELOAD_DDR"`) so the firmware knows to use it;
see docs/apps/vit_inference.md.

Output: src/ips/pulpenix_sw/apps/vit_inference/ddr_sim_mem.hex
  (accessible at simulation time via app_src_dir/ddr_sim_mem.hex symlink)
"""

import os

ROOT    = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
IN_BIN  = os.path.join(ROOT, "tools", "data", "vit_tiny", "weights.bin")
# Write straight into the vit_inference app dir; the simulator opens it at
# app_src_dir/ddr_sim_mem.hex (a symlink sim.make creates to the app source dir).
APP_DIR   = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "vit_inference")
OUT_HEX   = os.path.join(APP_DIR, "ddr_sim_mem.hex")
IMAGE_HEX = os.path.join(APP_DIR, "image_hex.txt")

DDR_WORD_BYTES = 16   # 128-bit DDR word

# Must match tools/data/weight_layout.h / vit_inference.c exactly.
DDR_WEIGHT_BASE        = 0
VIT_WEIGHT_TOTAL_BYTES = 5685888
DDR_ADDR_IMAGE         = DDR_WEIGHT_BASE + VIT_WEIGHT_TOTAL_BYTES + 4096
VIT_IMAGE_BYTES        = 196 * 768


def _readmemh_line(chunk: bytes) -> str:
    # $readmemh MSB-first: byte 15 is leftmost, byte 0 is rightmost.
    padded = chunk + b'\x00' * (DDR_WORD_BYTES - len(chunk))
    return ''.join(f"{b:02x}" for b in reversed(padded))


def gen() -> None:
    if not os.path.exists(IN_BIN):
        raise FileNotFoundError(f"Missing: {IN_BIN}\nRun pack_weights.py first.")

    with open(IN_BIN, "rb") as f:
        data = f.read()

    remainder = len(data) % DDR_WORD_BYTES
    if remainder:
        data += b'\x00' * (DDR_WORD_BYTES - remainder)
    n_words = len(data) // DDR_WORD_BYTES
    print(f"[gen_ddr_sim_mem] weights: {len(data)} B -> {n_words} 128-bit words")

    with open(OUT_HEX, "w") as f:
        # One dummy leading line so data word i lands at mem[i+1] — matches
        # load_from_ddr()/store_to_ddr()'s +16-byte pre-increment (see the
        # original comment this replaced, preserved in git history).
        f.write("0" * (DDR_WORD_BYTES * 2) + "\n")   # mem[0] = dummy (never read)
        for i in range(n_words):
            chunk = data[i * DDR_WORD_BYTES : (i + 1) * DDR_WORD_BYTES]
            f.write(_readmemh_line(chunk) + "\n")
        n_lines = n_words + 1

        if os.path.exists(IMAGE_HEX):
            with open(IMAGE_HEX) as imgf:
                img_bytes = bytes(int(v, 16) for line in imgf for v in line.split())
            if len(img_bytes) != VIT_IMAGE_BYTES:
                raise ValueError(f"{IMAGE_HEX}: expected {VIT_IMAGE_BYTES} bytes, "
                                 f"got {len(img_bytes)} — regenerate with gen_image.py")

            target_word = DDR_ADDR_IMAGE // DDR_WORD_BYTES
            target_line = target_word + 1   # same +1 dummy-line offset as weights
            assert DDR_ADDR_IMAGE % DDR_WORD_BYTES == 0, "DDR_ADDR_IMAGE must be 16-byte aligned"
            assert target_line >= n_lines, "image region overlaps the weight blob"

            f.write(f"@{target_line:x}\n")
            n_img_words = len(img_bytes) // DDR_WORD_BYTES
            for i in range(n_img_words):
                chunk = img_bytes[i * DDR_WORD_BYTES : (i + 1) * DDR_WORD_BYTES]
                f.write(_readmemh_line(chunk) + "\n")
            print(f"[gen_ddr_sim_mem] image: {len(img_bytes)} B -> {n_img_words} words "
                 f"at DDR byte {DDR_ADDR_IMAGE} (line @{target_line:x})")
        else:
            print(f"[gen_ddr_sim_mem] no {IMAGE_HEX} found — image region left unset "
                 f"(firmware falls back to zero placeholder patches unless it's "
                 f"a stale run; run gen_image.py first for a real image in sim)")

    print(f"[gen_ddr_sim_mem] Wrote {OUT_HEX}")
    print(f"[gen_ddr_sim_mem] Ready for simulation (loaded via app_src_dir/ddr_sim_mem.hex).")


if __name__ == "__main__":
    gen()
