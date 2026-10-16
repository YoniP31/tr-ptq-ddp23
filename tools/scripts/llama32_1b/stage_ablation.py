#!/usr/bin/env python3
"""Stage-by-stage ablation (the diagnosis method): replace ONE pipeline stage of an operator by exact float and see
how much of the error disappears. Real activations from gather_activations.py.
Usage: python3 stage_ablation.py rmsnorm|swiglu|attention
  rmsnorm   : shipped-style pipeline (mean, ln, half, exp, recip, final) -> shows the int8 output clip dominates
  swiglu    : fix1 pipeline (exp1, ln, exp2, final) on gate/up elements, binned by |gate|
  attention : int8 QKV / Q4.4 scores / VPU tiles / renormalize, short vs long prompts
"""
import math
import os
import pickle
import sys

import numpy as np
import torch
from safetensors import safe_open

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import tr_vpu_model as vpu  # noqa: E402
from models.llama32_1b import rmsnorm_exact, ln_eval_fix1, CKPT_W8A8, N_LAYERS  # noqa: E402
import models.vpu_softmax_attn as VA  # noqa: E402

ACTS = pickle.load(open(os.path.join(ROOT, "tools", "data", "llama32_1b", "cache", "acts.pkl"), "rb"))
FW, SC, ANCH = 4, 16, vpu.exp_anchor_table(8, 8)


# ------------------------------------------------------------------ RMSNorm
def _rms_pipe(x_real, gamma, exact, log2n=11):
    in_scale = np.max(np.abs(x_real)) / 127.0
    xc = np.clip(np.round(x_real / in_scale), -128, 127).astype(np.int64)
    S = int(np.sum(xc ** 2)); shift = FW + log2n
    m = S / float(1 << shift) if "mean" in exact else ((S + (1 << (shift - 1))) >> shift)
    log_s = math.log(max(m, 1e-9) / SC) * SC if "ln" in exact else vpu.ln_eval(int(round(m)), FW, 2 * FW)
    reg = -log_s / 2.0 if "half" in exact else -(int(round(log_s)) >> 1)
    ctrl = max(-128, min(127, reg)); growth = ctrl > 0; g = -ctrl if growth else ctrl
    E = math.exp(g / SC) * SC if "exp" in exact else vpu.exp_eval(int(round(g)), FW, ANCH, 8, 3)
    if growth:
        inv = (SC * SC) / max(E, 1e-9) if "recip" in exact else max(0, min(127, round(SC * SC / max(int(round(E)), 1))))
    else:
        inv = E
    y = np.clip(xc * inv / SC, -128, 127) if "final" in exact else np.clip((xc * int(round(inv))) >> FW, -128, 127)
    return y.astype(np.float64) / SC * gamma, growth


def rmsnorm():
    with safe_open(os.path.join(CKPT_W8A8, "model.safetensors"), framework="pt") as f:
        gam = [(f.get_tensor(f"model.layers.{L}.input_layernorm.weight").float().numpy().astype(np.float64),
                f.get_tensor(f"model.layers.{L}.post_attention_layernorm.weight").float().numpy().astype(np.float64)) for L in range(N_LAYERS)]
    rng = np.random.default_rng(0)
    vec = [(d["layers"][L][k][t].astype(np.float64), gam[L][0 if k == "x" else 1]) for d in ACTS for L in range(N_LAYERS)
           for k in ("x", "x1") for t in range(len(d["ids"]))]
    vec = [vec[i] for i in rng.choice(len(vec), min(1500, len(vec)), replace=False)]
    ref = [rmsnorm_exact(x, g) for x, g in vec]
    growth = np.array([_rms_pipe(x, g, set())[1] for x, g in vec])
    rr = lambda a, b: np.linalg.norm(a - b) / np.linalg.norm(b)
    cfgs = [("baseline (all hw)", set()), ("exact: mean", {"mean"}), ("exact: ln", {"ln"}), ("exact: half", {"half"}),
            ("exact: exp", {"exp"}), ("exact: recip", {"recip"}), ("exact: final (no int8 output clip)", {"final"}),
            ("all stages exact except the clip: mean+ln+half+exp+recip", {"mean", "ln", "half", "exp", "recip"}),
            ("all exact incl. final (= quantization floor)", {"mean", "ln", "half", "exp", "recip", "final"})]
    print(f"{len(vec)} real vectors, growth branch {growth.mean()*100:.0f}%   median rel-RMSE: all | growth | decay")
    for name, ex in cfgs:
        e = np.array([rr(_rms_pipe(x, g, ex)[0], r) for (x, g), r in zip(vec, ref)])
        print(f"  {name:62s} {np.median(e):7.4f} | {np.median(e[growth]):7.4f} | {np.median(e[~growth]):7.4f}")


# ------------------------------------------------------------------ SwiGLU
def _sw_pipe(x, g, ex):
    a = -abs(x)
    E = math.exp(a / SC) * SC if "exp1" in ex else vpu.exp_eval(a, FW, ANCH, 8, None)
    pre = E + SC
    lv = math.log(max(pre, 1e-9) / SC) * SC if "ln" in ex else ln_eval_fix1(int(round(pre)), FW, 2 * FW)
    nl = -lv if "ln" in ex else max(-128, min(127, -lv))
    rc = math.exp(nl / SC) * SC if "exp2" in ex else vpu.exp_eval(int(round(nl)), FW, ANCH, 8, None)
    sig = SC / (1 + math.exp(-x / SC)) if "sigma" in ex else ((SC - rc) if x < 0 else rc)
    prod = x * sig * g
    return prod / 256.0 if "final" in ex else float(max(-128, min(127, (int(round(prod)) + 128) >> 8)))


def swiglu():
    gate = np.concatenate([d["layers"][L]["gate"].ravel() for d in ACTS if not d["long"] for L in range(N_LAYERS)]).astype(np.float64)
    up = np.concatenate([d["layers"][L]["up"].ravel() for d in ACTS if not d["long"] for L in range(N_LAYERS)]).astype(np.float64)
    idx = np.random.default_rng(0).choice(len(gate), 20000, replace=False); gs, us = gate[idx], up[idx]
    gi = np.clip(np.round(gs * 16), -128, 127).astype(np.int64); usc = np.max(np.abs(us)) / 127.0
    ui = np.clip(np.round(us / usc), -128, 127).astype(np.int64)
    ref = gs / (1 + np.exp(-gs)) * us; floor = (gi / 16) / (1 + np.exp(-gi / 16)) * ui * usc
    bins = [0, 0.0625, 0.125, 0.25, 0.5, 1, 2, 64]
    def rep(name, y):
        row = f"{name:30s} ALL={np.sqrt(np.mean((y-ref)**2))/np.sqrt(np.mean(ref**2)):.4f} |"
        for lo, hi in zip(bins[:-1], bins[1:]):
            m = (np.abs(gs) >= lo) & (np.abs(gs) < hi); row += f" {np.sqrt(np.mean((y[m]-ref[m])**2))/np.sqrt(np.mean(ref[m]**2)):5.2f}"
        print(row, flush=True)
    print("20000 sampled real elements; columns: ALL | rel-RMSE in |gate| bins", bins)
    rep("quantization floor", floor)
    for name, ex in [("baseline", set()), ("exact: exp1", {"exp1"}), ("exact: ln", {"ln"}), ("exact: exp2", {"exp2"}),
                     ("exact: final (no int8 rounding)", {"final"}), ("exact: whole sigmoid chain", {"sigma"}),
                     ("exact chain + exact final", {"sigma", "final"})]:
        rep(name, np.array([_sw_pipe(int(x), int(g), ex) for x, g in zip(gi, ui)]) * usc)


# ------------------------------------------------------------------ attention
def attention():
    V = [("int8 QKV only (exact softmax)", dict(score_quant=False, softmax="exact")),
         ("+ Q4.4 score quant (exact softmax)", dict(score_quant=True, softmax="exact")),
         ("+ VPU tiles (shipped ln)", dict(score_quant=True, softmax="vpu")),
         ("+ VPU tiles, renormalized", dict(score_quant=True, softmax="vpu", renormalize=True))]
    res = {n: {False: [], True: []} for n, _ in V}
    for d in ACTS:
        for L in range(N_LAYERS):
            q, k, v = (d["layers"][L][n].astype(np.float64) for n in "qkv"); ref = VA.attention_exact_fast(q, k, v)
            for n, kw in V:
                res[n][d["long"]].append(np.linalg.norm(VA.attention_vpu(q, k, v, **kw) - ref) / np.linalg.norm(ref))
    print(f"{'stage':40s} {'short %':>8s} {'long %':>8s}")
    for n, _ in V:
        print(f"{n:40s} {100*np.mean(res[n][False]):8.2f} {100*np.mean(res[n][True]):8.2f}")


if __name__ == "__main__":
    {"rmsnorm": rmsnorm, "swiglu": swiglu, "attention": attention}[sys.argv[1]]()
