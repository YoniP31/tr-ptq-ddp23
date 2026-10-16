#!/usr/bin/env python3
"""Operator-level knob ablation on cached real activations (run gather_activations.py first).

Each experiment is a list of (label, Knobs); every config is scored on the operators it can affect:
  RMS  = median relative RMSE of rmsnorm over real residual vectors (BOS excluded: it is computed exact)
  SW   = median over (token, layer) rows of the relative RMSE of silu(gate)*up, excluding the rare |gate|>7.94 elements
  ATT  = mean relative RMSE of the attention output (short / long prompts)
Usage: python3 ablate.py [T1 T2 ...]   (default: all)    Output also appended to cache/ablation_out.txt
"""
import math
import os
import pickle
import sys
import time

import numpy as np
import torch
from safetensors import safe_open

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision")); sys.path.insert(0, HERE)
import models.vpu_ops as O  # noqa: E402
from models.vpu_ops import Knobs, RECOMMENDED, with_  # noqa: E402
from models.llama32_1b import rmsnorm_exact, load_w8a8_layer_weights, CKPT_W8A8, N_LAYERS  # noqa: E402
from models.vpu_softmax_attn import attention_exact_fast  # noqa: E402
from prompts import CAL_PROMPTS  # noqa: E402

CACHE = os.path.join(ROOT, "tools", "data", "llama32_1b", "cache")
ACTS = pickle.load(open(os.path.join(CACHE, "acts.pkl"), "rb"))
LOG = open(os.path.join(CACHE, "ablation_out.txt"), "a")


def say(s=""):
    print(s, flush=True); LOG.write(s + "\n"); LOG.flush()


# ---------------------------------------------------------------- data
def _gammas():
    out = []
    with safe_open(os.path.join(CKPT_W8A8, "model.safetensors"), framework="pt") as f:
        for L in range(N_LAYERS):
            p = f"model.layers.{L}."
            out.append((f.get_tensor(p + "input_layernorm.weight").float().numpy().astype(np.float64),
                        f.get_tensor(p + "post_attention_layernorm.weight").float().numpy().astype(np.float64)))
    return out


GAM = _gammas()
rng = np.random.default_rng(0)
RMS_SET = [(d["layers"][L][key][t].astype(np.float64), GAM[L][0 if key == "x" else 1])
           for d in ACTS for L in range(N_LAYERS) for key in ("x", "x1") for t in range(1, len(d["ids"]))]
RMS_SET = [RMS_SET[i] for i in rng.choice(len(RMS_SET), min(2500, len(RMS_SET)), replace=False)]
RMS_REF = [rmsnorm_exact(x, g) for x, g in RMS_SET]
SHORT = [d for d in ACTS if not d["long"]]
ATT_REF = {}


def _att_ref(pi, L):
    if (pi, L) not in ATT_REF:
        l = ACTS[pi]["layers"][L]; ATT_REF[(pi, L)] = attention_exact_fast(l["q"].astype(np.float64), l["k"].astype(np.float64), l["v"].astype(np.float64))
    return ATT_REF[(pi, L)]


# ---------------------------------------------------------------- evaluators
def eval_rms(K, fn=None):
    fn = fn or (lambda x, g: O.rmsnorm(x, g, K))
    e = [np.linalg.norm(fn(x, g) - r) / np.linalg.norm(r) for (x, g), r in zip(RMS_SET, RMS_REF)]
    return float(np.median(e))


def _sw_blocks():
    for pi, d in enumerate(ACTS):
        if d["long"]:
            continue
        for L in range(N_LAYERS):
            g = d["layers"][L]["gate"].astype(np.float64); u = d["layers"][L]["up"].astype(np.float64)
            yield pi, L, g, u


def _static_gains(K):
    """Per-layer static gain from the calibration prompts' largest |prod| row-max, leave-one-prompt-out."""
    total = K.sw_frac_w + 4
    rowmax = {}
    for pi, L, g, u in _sw_blocks():
        gi = np.clip(np.round(g / (1 / 16)), -128, 127).astype(np.int8)
        us = np.max(np.abs(u), axis=1, keepdims=True) / 127.0
        ui = np.clip(np.round(u / us), -128, 127).astype(np.int8)
        rowmax[(pi, L)] = float(np.max(np.abs(O.swiglu_prod(gi, ui, K))))
    cal = {i for i, d in enumerate(ACTS) if d["prompt"] in CAL_PROMPTS}
    return {(pi, L): O.static_gain(max(rowmax[(q, L)] for q in cal if q != pi), total)
            for pi in range(len(ACTS)) if not ACTS[pi]["long"] for L in range(N_LAYERS)}


def eval_sw(K, compiled_fn=None):
    st = _static_gains(K) if (compiled_fn is None and K.sw_gain == "static") else None
    row_err, agg_num, agg_den = [], 0.0, 0.0
    for pi, L, g, u in _sw_blocks():
        ref = g / (1 + np.exp(-g)) * u
        gi = np.clip(np.round(g / (1 / 16)), -128, 127).astype(np.int8)
        us = np.max(np.abs(u), axis=1, keepdims=True) / 127.0
        ui = np.clip(np.round(u / us), -128, 127).astype(np.int8)
        if compiled_fn is not None:
            h = compiled_fn(gi, ui).astype(np.float64) * us
        else:
            y, e = O.swiglu(gi, ui, K, static_e=(st[(pi, L)] if st else 0))
            h = y.astype(np.float64) * us / (2.0 ** e)
        ok = np.abs(g) <= 7.9375                                   # drop the clipped outlier elements
        d2 = np.where(ok, h - ref, 0.0); r2 = np.where(ok, ref, 0.0)
        row_err.extend(np.linalg.norm(d2, axis=1) / np.maximum(np.linalg.norm(r2, axis=1), 1e-12))
        agg_num += float(np.sum(d2 ** 2)); agg_den += float(np.sum(r2 ** 2))
    return float(np.median(row_err)), math.sqrt(agg_num / agg_den)


def eval_att(K):
    res = {False: [], True: []}
    for pi, d in enumerate(ACTS):
        for L in range(N_LAYERS):
            l = d["layers"][L]; q, k, v = (l[n].astype(np.float64) for n in "qkv")
            ref = _att_ref(pi, L)
            res[d["long"]].append(np.linalg.norm(O.attention(q, k, v, K) - ref) / np.linalg.norm(ref))
    return float(np.mean(res[False])), float(np.mean(res[True]))


def table(title, rows, ops=("rms", "sw", "att")):
    say(f"\n=== {title} ===")
    say(f"{'config':44s} {'RMS %':>7s} {'SW row-med %':>13s} {'SW agg %':>9s} {'ATT short %':>12s} {'ATT long %':>11s}")
    for label, K in rows:
        t0 = time.time()
        if K is None:                                   # as shipped: each operator with its own shipped-like knobs
            r, s, a = eval_rms(RMS_SH) * 100, eval_sw(SW_SH), eval_att(Knobs(ln_mode="shipped"))
        else:
            r = eval_rms(K) * 100 if "rms" in ops else None
            s = eval_sw(K) if "sw" in ops else None
            a = eval_att(K) if "att" in ops else None
        f = lambda v: f"{v:7.2f}" if v is not None else f"{'-':>7s}"
        say(f"{label:44s} {f(r)} {f(s[0]*100) if s else '      -':>13s} {f(s[1]*100) if s else '      -':>9s} "
            f"{f(a[0]*100) if a else '      -':>12s} {f(a[1]*100) if a else '      -':>11s}   ({time.time()-t0:.0f}s)")


# ---------------------------------------------------------------- experiments
R = RECOMMENDED
RMS_SH = Knobs(ln_mode="shipped", rms_k=0, rms_inv_bits=0, rms_dynamic_shift=False, rms_round=False)
SW_SH = Knobs(ln_mode="shipped", sw_frac_w=4, sw_scratch_bits=8, sw_gain="none")
EXPERIMENTS = {
 "T0": ("Reference rows (as shipped, compiled / original models)", None),
 "T1": ("Shared ln unit: mode, segments (rest = recommended)", [
     ("ln shipped (3 floored shifts)", with_(R, ln_mode="shipped")),
     ("ln fix1 (one rounded x11/16)", with_(R, ln_mode="fix1")),
     ("ln pwl 1 segment", with_(R, ln_segments=1)),
     ("ln pwl 2 segments  [recommended]", R),
     ("ln pwl 4 segments", with_(R, ln_segments=4))]),
 "T2": ("One unified ln unit shared by all three operators (BITS), RMSNorm k = min(3, B-4)", [
     ("per-operator BITS (4 / 4+k / fw)  [rec.]", R),
     ("unified B=4", with_(R, ln_unified_bits=4, rms_k=0)),
     ("unified B=5", with_(R, ln_unified_bits=5, rms_k=1)),
     ("unified B=6", with_(R, ln_unified_bits=6, rms_k=2)),
     ("unified B=7", with_(R, ln_unified_bits=7, rms_k=3)),
     ("unified B=8", with_(R, ln_unified_bits=8, rms_k=3)),
     ("unified B=7, ln out 10 bits", with_(R, ln_unified_bits=7, rms_k=3, ln_out_bits=10)),
     ("unified B=7, ln out 9 bits", with_(R, ln_unified_bits=7, rms_k=3, ln_out_bits=9))]),
 "T3": ("SwiGLU sigmoid-chain FRAC_W (shared exp/alpha width)", [
     ("fw=4, ln fix1 (old best)", with_(R, sw_frac_w=4, ln_mode="fix1")),
     ("fw=4, 2-seg ln", with_(R, sw_frac_w=4)),
     ("fw=5, 2-seg ln", with_(R, sw_frac_w=5)),
     ("fw=6, 2-seg ln  [recommended]", R),
     ("fw=8, 2-seg ln", with_(R, sw_frac_w=8))]),
 "T4": ("SwiGLU output gain", [
     ("gain none", with_(R, sw_gain="none")),
     ("gain static per layer (leave-one-prompt-out)", with_(R, sw_gain="static")),
     ("gain dynamic per token  [recommended]", R)]),
 "T5": ("SwiGLU silu intermediate stored width (scratch_a), full width is 8+fw = 14 bits", [
     ("wide (no loss)  [recommended]", R),
     ("14 bits", with_(R, sw_scratch_bits=14)),
     ("12 bits", with_(R, sw_scratch_bits=12)),
     ("10 bits", with_(R, sw_scratch_bits=10)),
     ("8 bits (old early int8)", with_(R, sw_scratch_bits=8))]),
 "T6": ("ln coefficient precision (2 segments; fixed-point slope/intercept/ln2)", [
     ("float coefficients  [recommended]", R),
     ("coef 12 bits", with_(R, ln_coef_bits=12)),
     ("coef 10 bits", with_(R, ln_coef_bits=10)),
     ("coef 8 bits", with_(R, ln_coef_bits=8)),
     ("coef 6 bits", with_(R, ln_coef_bits=6))]),
 "T7": ("RMSNorm: extra mean bits k, inv_rms extra bits, output shift, rounding", [
     ("k=3 inv=8 dyn round  [recommended]", R),
     ("k=0", with_(R, rms_k=0)), ("k=1", with_(R, rms_k=1)), ("k=2", with_(R, rms_k=2)),
     ("inv bits 0", with_(R, rms_inv_bits=0)), ("inv bits 4", with_(R, rms_inv_bits=4)),
     ("fixed Q4.4 output (no dynamic shift)", with_(R, rms_dynamic_shift=False)),
     ("no rounding (mean shift / halving / output)", with_(R, rms_round=False))]),
 "T8": ("Softmax tile / attention", [
     ("tile skip on, no renorm  [recommended]", R),
     ("tile skip off", with_(R, sm_tile_skip=False)),
     ("renormalize", with_(R, sm_renorm=True))]),

 "T9": ("RMSNorm attribution: add-one-in from shipped, leave-one-out from recommended", [
     ("shipped-like (floor shifts, narrow, fixed Q4.4)", RMS_SH),
     ("  + rounding", with_(RMS_SH, rms_round=True)),
     ("  + ln pwl 2-seg", with_(RMS_SH, ln_mode="pwl")),
     ("  + k=3 extra mean bits", with_(RMS_SH, rms_k=3)),
     ("  + inv_rms 8 extra bits", with_(RMS_SH, rms_inv_bits=8)),
     ("  + dynamic output shift", with_(RMS_SH, rms_dynamic_shift=True)),
     ("recommended", R),
     ("  - rounding", with_(R, rms_round=False)),
     ("  - ln pwl (shipped ln)", with_(R, ln_mode="shipped")),
     ("  - k (k=0)", with_(R, rms_k=0)),
     ("  - inv_rms bits (0)", with_(R, rms_inv_bits=0)),
     ("  - dynamic shift (fixed Q4.4)", with_(R, rms_dynamic_shift=False))]),
 "T10": ("SwiGLU attribution: add-one-in from shipped-like, leave-one-out from recommended", [
     ("shipped-like (ln shipped, fw4, 8-bit silu, no gain)", SW_SH),
     ("  + ln pwl 2-seg", with_(SW_SH, ln_mode="pwl")),
     ("  + chain fw=6", with_(SW_SH, sw_frac_w=6)),
     ("  + wide silu intermediate", with_(SW_SH, sw_scratch_bits=None)),
     ("  + dynamic output gain", with_(SW_SH, sw_gain="dynamic")),
     ("recommended", R),
     ("  - ln pwl (shipped ln)", with_(R, ln_mode="shipped")),
     ("  - chain fw (4)", with_(R, sw_frac_w=4)),
     ("  - wide silu (8 bit)", with_(R, sw_scratch_bits=8)),
     ("  - output gain (none)", with_(R, sw_gain="none"))]),
 "T11": ("Candidate shared-datapath configs", [
     ("as shipped (RMS / SW / ATT shipped-like)", None),
     ("RECOMMENDED", O.RECOMMENDED),
     ("FALLBACK", O.FALLBACK),
     ("FALLBACK + 2-seg ln", with_(O.FALLBACK, ln_segments=2)),
     ("FALLBACK + fw=6, unified B=6, k=2", with_(O.FALLBACK, sw_frac_w=6, ln_unified_bits=6, rms_k=2)),
     ("FALLBACK + dynamic RMS shift", with_(O.FALLBACK, rms_dynamic_shift=True)),
     ("FALLBACK + scratch 14 (wide)", with_(O.FALLBACK, sw_scratch_bits=None))]),
 "T12": ("SwiGLU gain realization (is the exact row max needed?)", [
     ("dynamic exact row max (2 passes)  [rec.]", R),
     ("bound: max|silu| * max|up|", with_(R, sw_gain="bound")),
     ("bound, +1 offset", with_(R, sw_gain="bound", sw_gain_offset=1)),
     ("bound, +2 offset", with_(R, sw_gain="bound", sw_gain_offset=2)),
     ("bound from largest gate code only", with_(R, sw_gain="bound_xmax")),
     ("bound from largest gate code, +1", with_(R, sw_gain="bound_xmax", sw_gain_offset=1)),
     ("bound from largest gate code, +2", with_(R, sw_gain="bound_xmax", sw_gain_offset=2)),
     ("none (e = 0)", with_(R, sw_gain="none"))]),
}
OPS = {"T1": ("rms", "sw", "att"), "T2": ("rms", "sw", "att"), "T3": ("sw",), "T4": ("sw",), "T5": ("sw",),
       "T6": ("rms", "sw", "att"), "T7": ("rms",), "T8": ("att",), "T9": ("rms",), "T10": ("sw",), "T11": ("rms", "sw", "att"), "T12": ("sw",)}


def t0():
    from models.llama32_1b import rmsnorm_hw_wide
    from infra.tr_math_hw import swiglu_hw_bestfit
    say("\n=== T0: reference rows (as shipped) ===")
    say(f"RMSNorm  rmsnorm_hw_wide (shipped)               : {eval_rms(None, lambda x, g: rmsnorm_hw_wide(x, g)) * 100:6.2f} %")
    r = eval_sw(None, compiled_fn=swiglu_hw_bestfit)
    say(f"SwiGLU   swiglu_hw_bestfit (compiled, shipped)    : row-median {r[0] * 100:6.2f} %   agg {r[1] * 100:6.2f} %")
    a = eval_att(Knobs(ln_mode="shipped"))
    say(f"Attention VPU softmax, shipped ln                  : short {a[0] * 100:6.2f} %   long {a[1] * 100:6.2f} %")
    say("Exact-softmax int8 QKV floor / exact ref are in docs (attention floor ~5%).")


if __name__ == "__main__":
    which = sys.argv[1:] or list(EXPERIMENTS)
    for name in which:
        title, rows = EXPERIMENTS[name]
        if name == "T0":
            t0()
        else:
            table(f"{name}: {title}", rows, OPS[name])
