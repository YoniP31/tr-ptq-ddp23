#!/usr/bin/env python3
"""Generate test data for apps/llama_rmsnorm_test from the golden package.

Input rows are taken from tools/data/llama32_1b/golden/golden_vectors.npz (written by
tools/scripts/llama32_1b/export_golden.py): real Llama RMSNorm rows (n = 2048)
and synthetic rows covering other lengths, small means and saturation.
Expected outputs are the bit-exact 12-bit Q6.6 apply codes of the flow (vpu_ops.HW: reciprocal-sqrt unit fed by the rounded mean,
apply shift 6), computed here.

Usage: python3 tools/scripts/testgen/gen_llama_rmsnorm.py
Output: src/ips/pulpenix_sw/apps/llama_rmsnorm_test/weights.h
"""
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from infra.emit import c_array, c_define, write_header  # noqa: E402
import models.vpu_ops as O  # noqa: E402

GOLDEN = os.path.join(ROOT, "tools", "data", "llama32_1b", "golden", "golden_vectors.npz")
OUT = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "llama_rmsnorm_test", "weights.h")

REAL = [0, 1]                       # real Llama rows, n = 2048
SYNTH = [7, 20, 8, 14, 5, 10, 3]    # n = 8, 8 (growth), 16 (growth), 64 (growth), 256, 1024 (growth), 2048


def main():
    d = np.load(GOLDEN, allow_pickle=True)
    K = O.HW
    so, lim = O.FW + K.rms_inv_bits + 4 - K.rms_out_frac, 1 << (K.rms_out_bits - 1)

    def apply(x):
        x = x.astype(np.int64)
        return np.clip((x * O.rms_trace(x, K)["inv"] + (1 << (so - 1))) >> so, -lim, lim - 1)

    rows = [(d[f"rms_xcode_{i}"], apply(d[f"rms_xcode_{i}"])) for i in REAL]
    rows += [(d[f"rmssyn_xcode_{i}"], apply(d[f"rmssyn_xcode_{i}"])) for i in SYNTH]
    lens = np.array([len(x) for x, _ in rows], dtype=np.int32)
    xs = np.concatenate([x for x, _ in rows]).astype(np.int8)
    ys = np.concatenate([y for _, y in rows]).astype(np.int16)
    dims = "\n".join([c_define("RMS_ROWS", len(rows)), c_define("RMS_TOTAL", int(lens.sum()))])
    arrays = "\n".join([c_array("rms_len", lens, "int32_t"),
                        c_array("rms_x_in", xs), c_array("rms_expected", ys, "int16_t")])
    write_header(OUT, sections=["// -- Dimensions", dims, "// -- Rows (concatenated) and expected output", arrays],
                 guard="LLAMA_RMSNORM_WEIGHTS_H")
    print(f"{len(rows)} rows, {int(lens.sum())} elements -> {OUT}")


if __name__ == "__main__":
    main()
