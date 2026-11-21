#!/usr/bin/env python3
"""Tables of a model-only variant of the frozen design with a Q4.6 ln-to-exp interface in the softmax tile (not built in RTL).

Frozen design (vpu_ops.HW, tables_hw.npz): per 8-key tile, S = sum raw(x - max) (exp backbone at FRAC_W = 4), ln S from the shared ln unit
(tr_ln_alu, BITS = 6, 10-bit output, i.e. Q4.6) rounded back to Q4.4, z = sat8(max + ln S) in Q4.4, p = raw(x - z) >> 4 (Q0.8), and on the
CPU lse = zmax + ln(sum EXP16[zmax - z]) and resc = EXP16[lse - z] in Q4.4 steps.
Variant (sm_z_frac = 6): the ln unit's Q4.6 output is kept (no round-back), z = sat10(4 max + ln S) in Q4.6 (10-bit signed: the same
real range, +-8, as the int8 Q4.4 z), the exponential's input 4 x - z is formed and saturated at 10 bits with 6 fractional bits, and the
exponential runs at FRAC_W = 6 (p = raw6(4 x - z) >> 6). Pass 1 (S on Q4.4 differences x - max), the tile skip, RMSNorm and SwiGLU are
unchanged; the CPU log-sum-exp uses EXP64[d] = round(65536 exp(-d / 64)), d = 0..1023, and rounds ln to 6 fractional bits.

Output: tools/data/llama32_1b/golden/tables_hw_sm_q46.npz = tables_hw.npz with ln16 replaced by the Q4.6 table, plus raw6 [1024]
(exp backbone product for d = -512..511 at FRAC_W = 6, 14 fractional bits) and knobs["sm_z_frac"] = 6. tables_hw.npz is not modified.
Checks: the Q4.4 table is the Q4.6 table rounded back by 2 bits (as ln_unit does); the variant tile (numpy, below) against
fw_torch on random tiles is run by sm_q46_check.py.
Usage: python3 tools/scripts/llama32_1b/export_tables_sm_q46.py
"""
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import models.vpu_ops as O  # noqa: E402
import models.vpu_softmax_attn as VA  # noqa: E402
import tr_vpu_model as V  # noqa: E402

GOLD = os.path.join(ROOT, "tools", "data", "llama32_1b", "golden")
SRC, OUT = os.path.join(GOLD, "tables_hw.npz"), os.path.join(GOLD, "tables_hw_sm_q46.npz")


def ln16_q46(K):
    """slice16 (Q.4) -> ln at the unit's native 6 fractional bits, 10-bit saturated (ln_unit without the round-back)."""
    B = K.ln_unified_bits
    ob = K.ln_out_bits or (B + 4)
    return np.array([O._ln_core(v << (B - O.FW), B, ob, K) if v > 0 else 0 for v in range(65536)], dtype=np.int64)


RAW6 = np.array([V.exp_eval_raw(d, 6, VA._ANCH, 8, 3) for d in range(-512, 512)], dtype=np.int64)


def tile_q46(x_i8, ln46):
    """One 8-key tile of the variant: probabilities (Q0.8) and z (Q4.6)."""
    x = x_i8.astype(np.int64)
    mx = x.max()
    S = int(VA._RAW[x - mx + 128].sum())
    z = int(np.clip(4 * mx + ln46[(S >> 8) & 0xFFFF], -512, 511))
    d2 = np.clip(4 * x - z, -512, 511)
    return np.minimum(RAW6[d2 + 512] >> 6, 255), z


def main():
    K = O.HW
    t = dict(np.load(SRC, allow_pickle=True))
    ln46 = ln16_q46(K)
    back = (ln46 + 2) >> 2                                   # ln_unit's round-back to Q4.4
    assert np.array_equal(np.clip(back, -128, 127), t["ln16"]), "Q4.4 table is not the rounded Q4.6 table"
    kn = json.loads(str(t["knobs"])); kn["sm_z_frac"] = 6
    t.update(ln16=ln46, raw6=RAW6, knobs=json.dumps(kn))
    np.savez(OUT, **t)
    print(f"{OUT}: ln16 Q4.6 range {ln46.min()}..{ln46.max()}, raw6 {RAW6.shape} (raw6[0 + 512] = {RAW6[512]}), knobs sm_z_frac=6")


if __name__ == "__main__":
    main()
