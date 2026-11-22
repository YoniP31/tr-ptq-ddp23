#!/usr/bin/env python3
"""Generate test data for apps/llama_attn_test: one head of causal attention, integer CPU orchestration around the VPU softmax tile.

Synthetic Q/K/V (S = 100 keys, D = 64) are quantized per head like tools/models/vpu_softmax_attn.py. For three query rows (valid keys
n = 100, 37, 8) the data holds the int32 scores, the requantizer multiplier and the expected int32 output y of
tools/models/attn_int.py (bit-exact model of the firmware, tile results from the bit-exact softmax model).

Usage: python3 tools/scripts/testgen/gen_llama_attn.py
Output: src/ips/pulpenix_sw/apps/llama_attn_test/weights.h
"""
import math
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
from infra.emit import c_array, c_define, write_header  # noqa: E402
from models import attn_int as A, vpu_softmax_attn as VA  # noqa: E402

GOLDEN = os.path.join(ROOT, "tools", "data", "llama32_1b", "golden", "golden_vectors.npz")
OUT = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "llama_attn_test", "weights.h")
S, D = 100, 64
NS = [100, 37, 8]


LN16 = np.load(GOLDEN, allow_pickle=True)["ln16"]      # the shipped ln table (shared unit, BITS = 6); the module default is stale


def tile(x8):
    p, z = VA.softmax_hw_ex_vec(x8[None], LN16)
    return p[0], int(z[0])


def main():
    rng = np.random.default_rng(7)
    Q = rng.normal(size=(S, 1, D)) * 1.5
    K = rng.normal(size=(S, 1, D)) * 1.5
    V = rng.normal(size=(S, 1, D))
    Qq, sq = VA._quant_head(Q, None); Kq, sk = VA._quant_head(K, None); Vq, _ = VA._quant_head(V, None)
    mult = int(round(sq[0] * sk[0] / math.sqrt(D) * 16 * (1 << 20)))
    accs, ys = [], []
    for n in NS:
        q = n - 1
        acc = (Kq[:n, 0, :] @ Qq[q, 0, :]).astype(np.int64)
        code = A.codes(acc, np.ones(n, dtype=bool), mult)
        ys.append(A.row_int(code, np.ones(n, dtype=bool), Vq[:n, 0, :], tile))
        accs.append(np.pad(acc, (0, S - n)))
    dims = "\n".join([c_define("AT_ROWS", len(NS)), c_define("AT_S", S), c_define("AT_D", D), c_define("AT_MULT", mult)])
    arrays = "\n".join([c_array("at_n", np.array(NS), "int32_t"), c_array("at_acc", np.array(accs), "int32_t"),
                        c_array("at_v", Vq[:, 0, :].astype(np.int8)), c_array("at_y_exp", np.array(ys), "int32_t")])
    write_header(OUT, sections=["// -- Dimensions", dims, "// -- Scores, values and expected output", arrays], guard="LLAMA_ATTN_WEIGHTS_H")
    print(f"mult={mult} -> {OUT}")


if __name__ == "__main__":
    main()
