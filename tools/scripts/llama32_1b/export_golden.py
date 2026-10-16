#!/usr/bin/env python3
"""Export golden input/output vectors (+ lookup tables) from the bit-exact Python reference (models/vpu_ops.py) for the
recommended and fallback configs, so a CUDA/other port can be checked bit-for-bit.
Output: tools/data/llama32_1b/golden/<config>.npz   (knobs stored as a JSON string under 'knobs')
Contents: ln_unit (inputs per operand BITS), rmsnorm (vectors, gamma, output), swiglu (int8 rows, y_i8, gain e),
          softmax tile (int8 tiles, uint8 probs, int8 z), attention (q,k,v, output), and the tables
          exp_raw[256] (tr_exp_alu_product_raw for d=-128..127), sigma[256], ln16[65536].
"""
import dataclasses
import json
import os
import pickle
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision")); sys.path.insert(0, HERE)
import models.vpu_ops as O  # noqa: E402
import models.vpu_softmax_attn as VA  # noqa: E402
from e2e_eval import static_gains  # noqa: E402
from models.llama32_1b import load_w8a8_layer_weights, CKPT_W8A8  # noqa: E402

CACHE = os.path.join(ROOT, "tools", "data", "llama32_1b", "cache", "acts.pkl")
OUT = os.path.join(ROOT, "tools", "data", "llama32_1b", "golden")


def export(name, K):
    acts = pickle.load(open(CACHE, "rb"))
    d = next(a for a in acts if a["prompt"] == "The capital of France is")
    rng = np.random.default_rng(0)
    out = {"knobs": np.array(json.dumps(dataclasses.asdict(K)))}
    # ln unit: operand BITS used by the three operators
    for ob in sorted({4, 4 + K.rms_k, K.sw_frac_w}):
        xs = np.concatenate([np.arange(1, 600), rng.integers(1, 1 << 16, 1400)]).astype(np.int64)
        out[f"ln_in_bits{ob}"] = xs
        out[f"ln_out_bits{ob}"] = np.array([O.ln_unit(int(v), ob, K) for v in xs], dtype=np.int64)
    out["exp_raw"] = VA._RAW.copy()
    out["sigma"] = O._sigma_table(K.sw_frac_w, O._ln_key(K)).copy()
    out["ln16"] = O._ln16(O._ln_key(K)).copy()
    # RMSNorm: real residual vectors (BOS excluded) with their layer gamma
    w = [load_w8a8_layer_weights(L) for L in (1, 8, 15)]
    xs, gs, ys = [], [], []
    for li, L in enumerate((1, 8, 15)):
        for key, gk in (("x", "ln1"), ("x1", "ln2")):
            for t in (1, 3, 5):
                x = d["layers"][L][key][t].astype(np.float64); g = w[li][gk].astype(np.float64)
                xs.append(x); gs.append(g); ys.append(O.rmsnorm(x, g, K))
    out["rms_x"], out["rms_gamma"], out["rms_y"] = np.array(xs), np.array(gs), np.array(ys)
    # SwiGLU: quantized int8 rows from real gate/up (+ static gain if the config uses one)
    for L in (1, 8, 15):
        g = d["layers"][L]["gate"].astype(np.float64)[:3]; u = d["layers"][L]["up"].astype(np.float64)[:3]
        gi = np.clip(np.round(g * 16), -128, 127).astype(np.int8)
        us = np.max(np.abs(u), axis=1, keepdims=True) / 127.0
        ui = np.clip(np.round(u / us), -128, 127).astype(np.int8)
        e0 = static_gains(K, d["prompt"])[L] if K.sw_gain == "static" else 0
        y, e = O.swiglu(gi, ui, K, static_e=e0)
        out[f"sw_gate_L{L}"], out[f"sw_up_L{L}"], out[f"sw_y_L{L}"], out[f"sw_e_L{L}"], out[f"sw_upscale_L{L}"] = gi, ui, y, e, us
    # softmax tile (shared N=8 primitive with this config's SM_P3 ln)
    tiles = np.concatenate([np.clip(np.round(-np.abs(rng.normal(0, s, (500, 8))) * 16), -128, 0) for s in (1.5, 3, 8)]).astype(np.int8)
    p, z = VA.softmax_hw_ex_vec(tiles, O._ln16(O._ln_key(K)))
    out["sm_tiles"], out["sm_probs"], out["sm_z"] = tiles, p, z
    # attention (one short prompt, layers 1 and 8)
    for L in (1, 8):
        q, k, v = (d["layers"][L][n].astype(np.float64) for n in "qkv")
        out[f"att_q_L{L}"], out[f"att_k_L{L}"], out[f"att_v_L{L}"], out[f"att_out_L{L}"] = q, k, v, O.attention(q, k, v, K)
    os.makedirs(OUT, exist_ok=True)
    np.savez_compressed(os.path.join(OUT, f"{name}.npz"), **out)
    print(f"wrote {name}.npz  ({len(out)} arrays)  knobs={dataclasses.asdict(K)}")


if __name__ == "__main__":
    export("recommended", O.RECOMMENDED)
    export("fallback", O.FALLBACK)
