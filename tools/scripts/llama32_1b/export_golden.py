#!/usr/bin/env python3
"""Export golden input/output vectors (+ lookup tables) from the bit-exact Python reference (models/vpu_ops.py) for the
`RECOMMENDED` knob set (the input rows of the firmware test generators in tools/scripts/testgen/; the frozen design's tables are
tables_hw.npz, export_tables.py hw), so a CUDA/other port can be checked bit-for-bit.
Output: tools/data/llama32_1b/golden/golden_vectors.npz   (knobs stored as a JSON string under 'knobs')
Contents: ln_unit (inputs per operand BITS), rmsnorm (vectors, gamma, output), swiglu (int8 rows, y_i8, gain e),
          softmax tile (int8 tiles, uint8 probs, int8 z), attention (q,k,v, output), and the tables
          exp_raw[256] (tr_exp_alu_product_raw for d=-128..127), sigma[256], recip[241] (RMSNorm growth reciprocal), ln16[65536].
Tile-level (what the host-sequenced RTL computes, bit-exact to emulation/tr_math_model.hpp rms_*/sw_*):
  rmsnorm: rms_xcode (int8 codes), rms_S / rms_mk / rms_logs / rms_half / rms_growth / rms_ew / rms_inv (the scalar chain, once per
           row), rms_ycode (int8 apply output); rmssyn_* = the same for synthetic rows (n = 8..2048, growth branch, saturation).
  swiglu:  sw_silu_L* (12-bit silu intermediate), sw_maxp_L* (max |silu*up| per row, unscaled); swsyn_* = synthetic rows
           (all-zero up -> e=12, tiny products, saturating).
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


def rms_tile_arrays(prefix, codes, K):
    """Scalar chain + apply output for each int8 code vector (lengths may differ -> object arrays stored per row)."""
    out = {}
    tr = [O.rms_trace(c, K) for c in codes]
    for key in ("S", "mk", "log_s", "half", "growth", "ew", "inv"):
        out[f"{prefix}_{key.replace('log_s', 'logs')}"] = np.array([int(t[key]) for t in tr], dtype=np.int64)
    sh = O.FW + K.rms_inv_bits
    for i, (c, t) in enumerate(zip(codes, tr)):
        out[f"{prefix}_xcode_{i}"] = c.astype(np.int8)
        out[f"{prefix}_ycode_{i}"] = np.clip((c * t["inv"] + (1 << (sh - 1))) >> sh, -128, 127).astype(np.int8)
    return out


def synthetic_rms_rows():
    """Rows like the RTL regression (N = 8..2048): uniform, bell, tiny (growth branch), constant, sparse, saturated."""
    rng = np.random.default_rng(1)
    rows = []
    for r in range(48):
        n = 1 << int(rng.choice([3, 4, 6, 8, 10, 11]))
        kind = r % 6
        if kind == 0: v = rng.integers(-128, 128, n)
        elif kind == 1: v = np.round(rng.standard_t(3, n) * 30)
        elif kind == 2: v = rng.integers(-3, 4, n)
        elif kind == 3: v = np.full(n, 40)
        elif kind == 4: v = np.where(rng.random(n) < 0.02, rng.integers(-127, 128, n), rng.integers(-2, 3, n))
        else: v = np.where(rng.random(n) < 0.5, 127, -128)
        v = np.clip(v, -128, 127).astype(np.int64)
        if kind in (1, 4): v[rng.integers(n)] = 127
        rows.append(v)
    return rows


def synthetic_swiglu_rows():
    rng = np.random.default_rng(2)
    gs, us = [], []
    for r, n in enumerate([8, 16, 64, 256, 1024, 8192] * 2):
        g = np.clip(np.round(rng.standard_t(3, n) * [40, 100][r % 2]), -128, 127).astype(np.int8)
        u = np.clip(np.round(rng.standard_t(3, n) * 60), -128, 127).astype(np.int8)
        if r == 1: u[:] = 0                                   # all-zero up -> e = 12 (left shift)
        if r == 2: g = np.clip(-128 + rng.integers(0, 8, n), -128, 127).astype(np.int8); u = rng.integers(-2, 3, n).astype(np.int8)
        if r == 3: u[:] = 127                                 # saturating
        gs.append(g); us.append(u)
    return gs, us


def selfcheck(name):
    z = np.load(os.path.join(OUT, f"{name}.npz"), allow_pickle=True)
    K = O.Knobs(**json.loads(str(z["knobs"])))
    bad = 0
    for pre in ("rms", "rmssyn"):
        n = len([k for k in z.files if k.startswith(f"{pre}_xcode_")])
        for i in range(n):
            t = O.rms_trace(z[f"{pre}_xcode_{i}"].astype(np.int64), K)
            bad += any(int(t[k]) != int(z[f"{pre}_{k.replace('log_s', 'logs')}"][i]) for k in ("S", "mk", "log_s", "half", "growth", "ew", "inv"))
    for L in (1, 8, 15):
        sil = O.swiglu_silu(z[f"sw_gate_L{L}"], K)
        bad += int(not np.array_equal(sil, z[f"sw_silu_L{L}"].astype(np.int64)))
        y, e = O.swiglu(z[f"sw_gate_L{L}"], z[f"sw_up_L{L}"], K)
        bad += int(not (np.array_equal(y, z[f"sw_y_L{L}"]) and np.array_equal(e, z[f"sw_e_L{L}"])))
    print(f"selfcheck {name}: {bad} mismatches")
    return bad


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
    out.update(rms_tile_arrays("rms", [np.clip(np.round(x / (np.max(np.abs(x)) / 127.0)), -128, 127).astype(np.int64) for x in xs], K))
    out.update(rms_tile_arrays("rmssyn", synthetic_rms_rows(), K))
    out["recip"] = np.array([min(4095, (65536 + (ew >> 1)) // max(ew, 1)) for ew in range(241)], dtype=np.int64)
    # SwiGLU: quantized int8 rows from real gate/up (+ static gain if the config uses one)
    for L in (1, 8, 15):
        g = d["layers"][L]["gate"].astype(np.float64)[:3]; u = d["layers"][L]["up"].astype(np.float64)[:3]
        gi = np.clip(np.round(g * 16), -128, 127).astype(np.int8)
        us = np.max(np.abs(u), axis=1, keepdims=True) / 127.0
        ui = np.clip(np.round(u / us), -128, 127).astype(np.int8)
        e0 = static_gains(K, d["prompt"])[L] if K.sw_gain == "static" else 0
        y, e = O.swiglu(gi, ui, K, static_e=e0)
        out[f"sw_gate_L{L}"], out[f"sw_up_L{L}"], out[f"sw_y_L{L}"], out[f"sw_e_L{L}"], out[f"sw_upscale_L{L}"] = gi, ui, y, e, us
        sil = O.swiglu_silu(gi, K)
        out[f"sw_silu_L{L}"] = sil.astype(np.int16)
        out[f"sw_maxp_L{L}"] = np.abs(sil * ui.astype(np.int64)).max(axis=1)
    gsyn, usyn = synthetic_swiglu_rows()
    for i, (gr, ur) in enumerate(zip(gsyn, usyn)):
        y, e = O.swiglu(gr[None], ur[None], K)
        sil = O.swiglu_silu(gr, K)
        out[f"swsyn_gate_{i}"], out[f"swsyn_up_{i}"], out[f"swsyn_y_{i}"], out[f"swsyn_e_{i}"] = gr, ur, y[0], e[0]
        out[f"swsyn_silu_{i}"], out[f"swsyn_maxp_{i}"] = sil.astype(np.int16), np.array(int(np.abs(sil * ur.astype(np.int64)).max()))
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
    export("golden_vectors", O.RECOMMENDED)
    assert selfcheck("golden_vectors") == 0
