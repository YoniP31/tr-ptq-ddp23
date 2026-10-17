#!/usr/bin/env python3
"""Generate test data for apps/llama_rmsnorm_test from the golden package.

Rows are taken from tools/data/llama32_1b/golden/recommended.npz (written by
tools/scripts/llama32_1b/export_golden.py): real Llama RMSNorm rows (n = 2048)
and synthetic rows covering other lengths, the growth branch and saturation.
Expected outputs are the bit-exact int8 apply outputs (rms_ycode / rmssyn_ycode).

Usage: python3 tools/scripts/testgen/gen_llama_rmsnorm.py
Output: src/ips/pulpenix_sw/apps/llama_rmsnorm_test/weights.h
"""
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from infra.emit import c_array, c_define, write_header  # noqa: E402

GOLDEN = os.path.join(ROOT, "tools", "data", "llama32_1b", "golden", "recommended.npz")
OUT = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "llama_rmsnorm_test", "weights.h")

REAL = [0, 1]                       # real Llama rows, n = 2048
SYNTH = [7, 20, 8, 14, 5, 10, 3]    # n = 8, 8 (growth), 16 (growth), 64 (growth), 256, 1024 (growth), 2048


def main():
    d = np.load(GOLDEN, allow_pickle=True)
    rows = [(d[f"rms_xcode_{i}"], d[f"rms_ycode_{i}"]) for i in REAL]
    rows += [(d[f"rmssyn_xcode_{i}"], d[f"rmssyn_ycode_{i}"]) for i in SYNTH]
    lens = np.array([len(x) for x, _ in rows], dtype=np.int32)
    xs = np.concatenate([x for x, _ in rows]).astype(np.int8)
    ys = np.concatenate([y for _, y in rows]).astype(np.int8)
    dims = "\n".join([c_define("RMS_ROWS", len(rows)), c_define("RMS_TOTAL", int(lens.sum()))])
    arrays = "\n".join([c_array("rms_len", lens, "int32_t"),
                        c_array("rms_x_in", xs), c_array("rms_expected", ys)])
    write_header(OUT, sections=["// -- Dimensions", dims, "// -- Rows (concatenated) and expected output", arrays],
                 guard="LLAMA_RMSNORM_WEIGHTS_H")
    print(f"{len(rows)} rows, {int(lens.sum())} elements -> {OUT}")


if __name__ == "__main__":
    main()
