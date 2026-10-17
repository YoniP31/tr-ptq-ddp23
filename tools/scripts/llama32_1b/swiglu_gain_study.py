#!/usr/bin/env python3
"""SwiGLU per-token output gain: how can the row max be avoided / made cheap? (docs/llama/hardware-spec.md, risk 1)
Schemes on real (token, layer) rows:  exact dynamic (2 passes) | bound (+offset) | bound with a row-class offset rule |
online rescale (single chain pass; when the running max grows, right-shift the int8 outputs already written).
Usage: python3 swiglu_gain_study.py   (needs cache/acts.pkl)"""
import math
import os
import pickle
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision")); sys.path.insert(0, HERE)
import models.vpu_ops as O  # noqa: E402
from prompts import CAL_PROMPTS  # noqa: E402

K = O.RECOMMENDED
TOTAL = K.sw_frac_w + 4
ACTS = pickle.load(open(os.path.join(ROOT, "tools", "data", "llama32_1b", "cache", "acts.pkl"), "rb"))


def gain(mx):
    return np.clip(np.floor(np.log2(127.0 * (1 << TOTAL) / np.maximum(mx, 1))).astype(np.int64), -8, 12)


def requant(prod, e):
    sh = TOTAL - e
    return np.clip((prod + (1 << (sh - 1))) >> sh, -128, 127)


def online_rescale(prod_groups, start=None):
    """prod_groups (G, 8) for ONE row, in processing order. Write each group at the running gain; whenever the gain
    drops, right-shift (with rounding) everything written so far. Returns final int8 values (G,8), final e, #rescale events,
    #int8 elements re-shifted in total."""
    gmx = np.abs(prod_groups).max(axis=-1)
    e_run = np.minimum.accumulate(gain(np.maximum.accumulate(gmx)))      # gain after seeing groups 0..j
    if start is not None:                                                  # begin from a guessed gain instead of the maximum (12)
        e_run = np.minimum(e_run, start)
    y = requant(prod_groups, e_run[:, None])
    levels = np.unique(e_run)[::-1]                                        # decreasing distinct gains
    events, shifted = 0, 0
    for k in range(1, len(levels)):
        d = int(levels[k - 1] - levels[k])
        sel = e_run > levels[k]                                            # groups written at a higher gain than the new level
        y[sel] = np.clip((y[sel] + (1 << (d - 1))) >> d, -128, 127)
        events += 1; shifted += int(sel.sum()) * 8
    return y, int(e_run[-1]), events, shifted


rows = []   # per (prompt, layer): gate (S,N), up (S,N)
for pi, d in enumerate(ACTS):
    if d["long"]:
        continue
    for L in range(16):
        rows.append((pi, L, d["layers"][L]["gate"].astype(np.float64), d["layers"][L]["up"].astype(np.float64)))
cal = {i for i, d in enumerate(ACTS) if d["prompt"] in CAL_PROMPTS}

# ---------- 1. how loose is the bound, and does the looseness depend on the row? ----------
sig = O._sigma_table(K.sw_frac_w, O._ln_key(K))
feat = []        # (log2 smax, looseness bits, in calibration set?)
store = []
for pi, L, g, u in rows:
    gi = np.clip(np.round(g * 16), -128, 127).astype(np.int8)
    us = np.max(np.abs(u), axis=1, keepdims=True) / 127.0
    ui = np.clip(np.round(u / us), -128, 127).astype(np.int8)
    prod = O.swiglu_prod(gi, ui, K)
    x = gi.astype(np.int64)
    smax = np.abs(x * sig[x + 128]).max(axis=-1); gmax = np.abs(ui.astype(np.int64)).max(axis=-1)
    mx = np.abs(prod).max(axis=-1)
    loose = np.log2(np.maximum(smax * gmax, 1) / np.maximum(mx, 1))
    for r in range(len(mx)):
        feat.append((math.log2(max(smax[r], 1)), loose[r], pi in cal, L))
    store.append((pi, L, g, u, us, prod, smax, gmax, mx))
F = np.array([(a, b, c, d) for a, b, c, d in feat], dtype=float)
print(f"rows: {len(F)}   looseness of the bound in bits: median {np.median(F[:,1]):.2f}  p10 {np.percentile(F[:,1],10):.2f}  p90 {np.percentile(F[:,1],90):.2f}")
print("looseness (bits) by log2(max|silu_wide|) bucket (the one-pass-known quantity):")
for lo, hi in [(0, 8), (8, 9), (9, 10), (10, 11), (11, 12), (12, 14), (14, 20)]:
    m = (F[:, 0] >= lo) & (F[:, 0] < hi)
    if m.sum():
        print(f"   log2 smax in [{lo},{hi}): n={m.sum():4d}  looseness median {np.median(F[m,1]):.2f}  min {F[m,1].min():.2f}  max {F[m,1].max():.2f}")

# ---------- 2. schemes, operator level ----------
def evaluate(name, gain_fn):
    row_err, num, den, sat, gap = [], 0.0, 0.0, 0.0, []
    nsat = ntot = 0
    for pi, L, g, u, us, prod, smax, gmax, mx in store:
        ref = g / (1 + np.exp(-g)) * u
        e_ex = gain(mx)[:, None]
        res = gain_fn(pi, L, prod, smax, gmax, mx)
        if isinstance(res, tuple):
            y, e = res
        else:
            e = res; y = requant(prod, e)
        h = y.astype(np.float64) * us / (2.0 ** e)
        ok = np.abs(g) <= 7.9375
        d2 = np.where(ok, h - ref, 0.0); r2 = np.where(ok, ref, 0.0)
        row_err.extend(np.linalg.norm(d2, axis=1) / np.maximum(np.linalg.norm(r2, axis=1), 1e-12))
        num += float(np.sum(d2 ** 2)); den += float(np.sum(r2 ** 2))
        nsat += int(np.sum(np.abs(y) >= 127)); ntot += y.size
        gap.extend((e_ex - e).ravel().tolist())
    print(f"{name:52s} row-med {np.median(row_err)*100:6.2f}%  agg {math.sqrt(num/den)*100:6.2f}%  clipped elems {100*nsat/ntot:7.4f}%  "
          f"gain gap vs exact (bits) mean {np.mean(gap):+.2f} max {np.max(gap):+.0f}")


def online_fn(pi, L, prod, smax, gmax, mx):
    ys, es = [], []
    for r in range(prod.shape[0]):
        y, e, _, _ = online_rescale(prod[r].reshape(-1, 8))
        ys.append(y.reshape(-1)); es.append(e)
    return np.array(ys), np.array(es)[:, None]


print("\n=== operator-level (recommended config, row-median / energy-weighted vs exact silu*up) ===")
evaluate("dynamic exact row max (two passes)", lambda pi, L, prod, smax, gmax, mx: gain(mx)[:, None])
for off in (0, 1, 2, 3):
    evaluate(f"bound = max|silu|*max|up|, offset +{off}", lambda pi, L, prod, smax, gmax, mx, o=off: np.clip(gain(smax * gmax) + o, -8, 12)[:, None])

# row-class rule: offset depends on log2(max|silu|) bucket; fit the per-bucket offset on CALIBRATION prompts only
bucket = lambda sm: np.digitize(np.log2(np.maximum(sm, 1)), [9, 10, 11, 12])
fit = {}
for b in range(5):
    m = (np.digitize(F[:, 0], [9, 10, 11, 12]) == b) & (F[:, 2] == 1)
    fit[b] = int(np.floor(np.percentile(F[m, 1], 5))) if m.sum() >= 5 else 0   # safe: 5th percentile of looseness (rare clipping)
print("fitted per-bucket offsets (calibration prompts only, bucket = log2 max|silu| <9,<10,<11,<12,>=12):", fit)
rule = lambda pi, L, prod, smax, gmax, mx: np.clip(gain(smax * gmax) + np.array([fit[b] for b in bucket(smax)]), -8, 12)[:, None]
evaluate("bound + row-class offset (fit on CAL prompts)", rule)
print("   same rule, restricted to HELD-OUT prompts (not in CAL):")
held = [s for s in store if s[0] not in cal]
store_all, store = store, held
evaluate("   bound + row-class offset, held-out only", rule)
evaluate("   dynamic exact, held-out only", lambda pi, L, prod, smax, gmax, mx: gain(mx)[:, None])
store = store_all

evaluate("online rescale (one chain pass + int8 right-shifts)", online_fn)

# ---------- 3. cost of the online scheme ----------
ev, sh, rowsn = [], [], 0
for pi, L, g, u, us, prod, smax, gmax, mx in store:
    for r in range(prod.shape[0]):
        _, _, e_, s_ = online_rescale(prod[r].reshape(-1, 8)); ev.append(e_); sh.append(s_ / prod.shape[1]); rowsn += 1
print(f"\nonline rescale cost: rescale events per row mean {np.mean(ev):.2f} (max {np.max(ev)}), re-shifted int8 elements per row "
      f"= {np.mean(sh):.2f}x the row length on average (max {np.max(sh):.2f}x); two-pass = 1.00x extra chain executions")


# ---------- 4. online rescale starting from a guess: bound-based gain + off0 ----------
print("\nonline rescale with a bound-derived starting gain (fewer rescale events):")
for off0 in (None, 2, 3, 4, 5):
    ev, sh, gap_bad = [], [], 0
    for pi, L, g, u, us, prod, smax, gmax, mx in store:
        e0 = None if off0 is None else np.clip(gain(smax * gmax) + off0, -8, 12)
        for r in range(prod.shape[0]):
            y, e_, n_ev, n_sh = online_rescale(prod[r].reshape(-1, 8), None if e0 is None else int(e0[r]))
            ev.append(n_ev); sh.append(n_sh / prod.shape[1]); gap_bad += int(e_ != gain(mx[r:r+1])[0])
    print(f"   start = bound gain + {off0}: rescale events/row mean {np.mean(ev):.2f} (p90 {np.percentile(ev,90):.0f}, max {np.max(ev)}), "
          f"re-shifted elements/row {np.mean(sh):.3f}x row length (max {np.max(sh):.2f}x), rows ending at a gain below exact: {gap_bad}/{len(ev)}")
