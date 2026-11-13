#!/usr/bin/env python3
"""Generate test data for apps/llama_swiglu_test from the golden package.

Rows come from tools/data/llama32_1b/golden/recommended.npz (written by
tools/scripts/llama32_1b/export_golden.py): real Llama FFN rows (n = 8192) and synthetic rows of other lengths,
including a row whose gain hits the cap. Expected outputs are the bit-exact 12-bit results and the row gain e of the HW2 flow (vpu_ops.HW2: symmetric 64-entry sigma, gain for 2047),
computed here from the input rows.

The simulation image loads at most 24 KB of initialized data, so the inputs are stored (gate, up) and the outputs are checked
through a position-weighted checksum: sum((i % 251 + 1) * out[i]) as int32.

Usage: python3 tools/scripts/testgen/gen_llama_swiglu.py
Output: src/ips/pulpenix_sw/apps/llama_swiglu_test/weights.h
"""
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from infra.emit import c_array, c_define, write_header  # noqa: E402
import models.vpu_ops as O  # noqa: E402

GOLDEN = os.path.join(ROOT, "tools", "data", "llama32_1b", "golden", "recommended.npz")
OUT = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "llama_swiglu_test", "weights.h")

REAL = [(1, 2)]                   # (layer, row): n = 8192, gain 2
SYNTH = [0, 1, 2, 3, 4]           # n = 8, 16 (gain at the cap), 64, 256, 1024


def main():
    d = np.load(GOLDEN, allow_pickle=True)
    def hw2(g, u):
        y, e = O.swiglu(g[None].astype(np.int64), u[None].astype(np.int64), O.HW2)
        return y[0].astype(np.int64), int(np.asarray(e).reshape(-1)[0])

    rows = []
    for g, u in [(d[f"sw_gate_L{L}"][r], d[f"sw_up_L{L}"][r]) for L, r in REAL] + [(d[f"swsyn_gate_{i}"], d[f"swsyn_up_{i}"]) for i in SYNTH]:
        y, e = hw2(g, u)
        rows.append((g, u, y, e))
    lens = np.array([len(g) for g, _, _, _ in rows], dtype=np.int32)
    es = np.array([e for _, _, _, e in rows], dtype=np.int32)
    cat = lambda i: np.concatenate([r[i] for r in rows]).astype(np.int8)
    chk = np.array([int(((np.arange(len(y)) % 251 + 1) * y.astype(np.int64)).sum()) for _, _, y, _ in rows], dtype=np.int32)
    dims = "\n".join([c_define("SW_ROWS", len(rows)), c_define("SW_TOTAL", int(lens.sum()))])
    arrays = "\n".join([c_array("sw_len", lens, "int32_t"), c_array("sw_e_exp", es, "int32_t"),
                        c_array("sw_sum_exp", chk, "int32_t"), c_array("sw_gate", cat(0)), c_array("sw_up", cat(1))])
    write_header(OUT, sections=["// -- Dimensions", dims, "// -- Rows (concatenated) and expected output", arrays],
                 guard="LLAMA_SWIGLU_WEIGHTS_H")
    print(f"{len(rows)} rows, {int(lens.sum())} elements -> {OUT}")


if __name__ == "__main__":
    main()
