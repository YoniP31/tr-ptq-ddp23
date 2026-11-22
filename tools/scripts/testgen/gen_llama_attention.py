#!/usr/bin/env python3
"""Generate test data for apps/llama_attention_test: multi-head GQA causal attention (H = 4, Hkv = 2, D = 64) over a 40-key int8 cache,
four query rows (n = 37..40 keys), integer end to end including the int8 output requantization.

Reference: attention_int in tools/models/attn_int.py (bit-exact model of tr_attention; tile results from the bit-exact softmax model
with the shipped ln table). Per-head scales come from the data (dynamic stand-in for the calibration), the output scale from the
exact attention output.

Usage: python3 tools/scripts/testgen/gen_llama_attention.py
Output: src/ips/pulpenix_sw/apps/llama_attention_test/weights.h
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
OUT = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "llama_attention_test", "weights.h")
S, H, HKV, D, NQ, SH = 40, 4, 2, 64, 4, 24
LN16 = np.load(GOLDEN, allow_pickle=True)["ln16"]


def tile(x8):
    p, z = VA.softmax_hw_ex_vec(x8[None], LN16)
    return p[0], int(z[0])


def main():
    rng = np.random.default_rng(11)
    Q = rng.normal(size=(S, H, D)) * 1.5
    K = rng.normal(size=(S, HKV, D)) * 1.5
    V = rng.normal(size=(S, HKV, D))
    g = H // HKV
    ex = VA.attention_exact_fast(Q, K, V)
    Qq, sq = VA._quant_head(Q, None); Kq, sk = VA._quant_head(K, None); Vq, sv = VA._quant_head(V, None)
    smult = np.array([round(sq[h] * sk[h // g] / math.sqrt(D) * 16 * (1 << 20)) for h in range(H)], dtype=np.int32)
    so = np.abs(ex).max(axis=(0, 2)) / 127.0
    omult = np.array([[round(sv[h // g] / 255.0 / so[h] * (1 << SH))] * D for h in range(H)], dtype=np.int32)
    pos0 = S - NQ
    exp = A.attention_int(Qq[pos0:], Kq, Vq, smult, omult, SH, pos0, tile)
    dims = "\n".join([c_define("AT_S", S), c_define("AT_H", H), c_define("AT_HKV", HKV), c_define("AT_D", D),
                      c_define("AT_NQ", NQ), c_define("AT_POS0", pos0), c_define("AT_OUT_SHIFT", SH)])
    arrays = "\n".join([c_array("at_score_mult", smult, "int32_t"), c_array("at_out_mult", omult, "int32_t"),
                        c_array("at_q", Qq[pos0:].astype(np.int8)), c_array("at_k", Kq.astype(np.int8)),
                        c_array("at_v", Vq.astype(np.int8)), c_array("at_out_exp", exp)])
    write_header(OUT, sections=["// -- Dimensions", dims, "// -- Quantized inputs and expected output", arrays], guard="LLAMA_ATTENTION_WEIGHTS_H")
    print(f"{NQ} rows x {H} heads -> {OUT}")


if __name__ == "__main__":
    main()
