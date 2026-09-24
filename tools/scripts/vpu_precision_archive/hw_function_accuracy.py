#!/usr/bin/env python3
"""
tools/scripts/vpu_precision_archive/hw_function_accuracy.py — numerical accuracy of the
fixed-point hardware/firmware primitives (gelu_hw, softmax_row, softmax_hw,
rmsnorm_hw) against exact float golden references, independent of the
ViT-Tiny end-to-end pipeline. See docs/vit_inference_completion_plan.md for
how this fits into the broader investigation, and the ISCAS paper-support
writeup for how these CSVs are used.

FOUR primitives, not three -- there are two distinct softmax
implementations in this codebase:
  - softmax_row  (tools/infra/quant.py): a hand-written CPU/firmware model,
    explicitly NOT RTL-verified hardware (see its own module docstring). This
    is what ViT-Tiny's real flash-attention firmware actually calls. Domain:
    raw int8 = nats (arbitrary row length, via online max-tracking).
  - softmax_hw   (tools/infra/tr_math_hw.py, newly bound in this
    investigation): the genuine RTL-verified SM_P1..SM_P4 FSM in
    tr_soc_ctrl_int.sv (CMD=0x01), sharing the same exp/ln backbone as
    gelu_hw and rmsnorm_hw -- this is "the shared fixed-point datapath"
    primitive. Domain: Q4.4 (same as gelu_hw, real range +-8), and FIXED to
    exactly 8 elements -- a genuine hardware constraint, not a test
    limitation. NOT used by ViT-Tiny's actual attention (which needs
    arbitrary-length rows; softmax_row exists specifically because this
    fixed-8 hardware primitive can't do that alone).

Each function is swept along the ONE parameter established to govern its
accuracy:
  - GELU: exhaustive over all 256 representable int8 codes (1D LUT, fixed
    Q4.4 domain -- the complete input space, not sampled).
  - softmax_row: row "spread" (max-min score in nats) x row length. EXP_LUT
    hard-zeros any entry >=18 nats below the row max.
  - softmax_hw: row spread in Q4.4 real units (0..16, the full domain) at
    the fixed n=8. No documented hard-zero constant (unlike softmax_row);
    accuracy is governed by the shared 8-entry exp-LUT backbone's coarser
    resolution instead.
  - rmsnorm_hw: per-8-group Sigma x^2 -- the parameter governing numerical
    validity (see known_issues.md and the RMSNorm finding in
    docs/vit_inference_completion_plan.md).

Usage:
  python3 tools/scripts/vpu_precision_archive/hw_function_accuracy.py --csv-dir out/
"""
import argparse
import csv as csvmod
import math
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from infra.tr_math_hw import gelu_hw, rmsnorm_hw, rmsnorm_hw_signguard_fixed, softmax_hw, softmax_hw_ex  # noqa: E402
from infra.quant import softmax_row  # noqa: E402

HW_GELU_SCALE = 1.0 / 16.0
RMSNORM_OUT_SCALE = 1.0 / 16.0
SOFTMAX_HW_IN_SCALE = 1.0 / 16.0    # Q4.4, same backbone/domain as gelu_hw
SOFTMAX_HW_OUT_SCALE = 1.0 / 255.0  # Q0.8 unsigned -> [0,1]
KL_EPS = 1e-6                        # additive smoothing so KL stays finite through hard-zeros


def _float_gelu(x):
    return x * 0.5 * (1.0 + np.vectorize(math.erf)(x / math.sqrt(2.0)))


def _float_softmax(real_vals):
    x = np.asarray(real_vals, dtype=np.float64)
    e = np.exp(x - x.max())
    return e / e.sum()


def _kl_div(p_float, p_hw):
    """
    KL(float || hw), shape-only: p_hw is renormalized to sum to 1 first.
    softmax_hw's log-sum-exp reconstruction (exp(x_i-max-ln(S)), no explicit
    divide-and-check -- see softmax_hw_sweep) does NOT guarantee its raw
    output sums to 1 (measured: ~1.14 mean, std ~0.05, entirely from
    tr_new_ln_scalar's approximation error in ln(S)) -- computing KL against
    the UNnormalized output would conflate that mass/calibration error with
    genuine shape error and can even go negative (impossible for true KL,
    and a sure sign something upstream isn't a valid distribution). Reported
    separately via total_mass_mean/std so both error modes stay legible.
    p_hw is also floored at KL_EPS after renormalization so a hard-zeroed
    key doesn't make this infinite.
    """
    total = p_hw.sum()
    p_hw_norm = p_hw / total if total > 0 else p_hw
    p_hw_safe = np.maximum(p_hw_norm, KL_EPS)
    mask = p_float > 0
    return float(np.sum(p_float[mask] * np.log(p_float[mask] / p_hw_safe[mask])))


# ---------------------------------------------------------------------------
# GELU
# ---------------------------------------------------------------------------
def gelu_sweep():
    """Exhaustive: every representable int8 code, Q4.4 (1/16) domain."""
    x_i8 = np.arange(-128, 128, dtype=np.int8)
    x_real = x_i8.astype(np.float64) * HW_GELU_SCALE
    hw_i8 = gelu_hw(x_i8)
    hw_real = hw_i8.astype(np.float64) * HW_GELU_SCALE
    float_real = _float_gelu(x_real)
    err = hw_real - float_real
    rows = [
        {"code": int(x_i8[i]), "x_value": float(x_real[i]), "hw_out": float(hw_real[i]),
         "golden_out": float(float_real[i]), "signed_err": float(err[i])}
        for i in range(256)
    ]
    worst_i = int(np.argmax(np.abs(err)))
    summary = {
        "max_abs_err": float(np.max(np.abs(err))),
        "mean_abs_err": float(np.mean(np.abs(err))),
        "rmse": float(np.sqrt(np.mean(err ** 2))),
        "worst_x_region": (float(x_real[max(0, worst_i - 2)]), float(x_real[min(255, worst_i + 2)])),
        "worst_x": float(x_real[worst_i]),
    }
    return rows, summary


# ---------------------------------------------------------------------------
# Softmax -- softmax_row (CPU/firmware, arbitrary length, what ViT-Tiny uses)
# ---------------------------------------------------------------------------
def softmax_row_sweep(spreads=(1, 2, 3, 5, 8, 10, 12, 15, 18, 20, 25, 30, 40, 60, 90, 120, 180),
                       lengths=(8, 32, 197), n_trials=300, seed=0):
    """
    n=197 is ViT-Tiny's real seq_len (CLS + 14x14 patches); 8 and 32 are the
    two "others" requested for contrast. Measured real operating spread
    (from actual ViT-Tiny Q/K, properly 1/sqrt(head_dim)-scaled): ~5-10 nats
    -- see docs/vit_inference_completion_plan.md. Sweep covers 1-180 nats,
    i.e. down to well below and up past 1 decade beyond that range and past
    the 18-nat cutoff.
    """
    rng = np.random.default_rng(seed)
    rows = []
    for n in lengths:
        for spread in spreads:
            tvd_list, p95_list, max_pe_list, kl_list, mass_z_list, frac_z_list, mass_list = [], [], [], [], [], [], []
            for _ in range(n_trials):
                row = rng.uniform(-spread, 0, size=n)
                row[rng.integers(0, n)] = 0.0
                row_i8 = np.clip(np.round(row), -127, 127).astype(np.int8)
                hw_i8 = softmax_row(row_i8)
                p_hw = hw_i8.astype(np.float64) / 127.0
                p_float = _float_softmax(row_i8.astype(np.float64))
                tvd = 0.5 * float(np.sum(np.abs(p_hw - p_float)))
                max_pe = float(np.max(np.abs(p_hw - p_float)))
                zeroed = hw_i8 == 0
                mass_zeroed = float(np.sum(p_float[zeroed])) if zeroed.any() else 0.0
                tvd_list.append(tvd)
                p95_list.append(tvd)
                max_pe_list.append(max_pe)
                kl_list.append(_kl_div(p_float, p_hw))
                mass_z_list.append(mass_zeroed)
                frac_z_list.append(float(np.mean(zeroed)))
                mass_list.append(float(p_hw.sum()))
            rows.append({
                "n": n, "spread_nats": spread,
                "tvd_mean": float(np.mean(tvd_list)),
                "tvd_p95": float(np.percentile(p95_list, 95)),
                "max_prob_err": float(np.mean(max_pe_list)),
                "kl_div": float(np.mean(kl_list)),
                "mass_zeroed_frac": float(np.mean(mass_z_list)),
                "keys_zeroed_frac": float(np.mean(frac_z_list)),
                "total_mass_mean": float(np.mean(mass_list)),
                "total_mass_std": float(np.std(mass_list)),
            })
    return rows


# ---------------------------------------------------------------------------
# Softmax -- STREAMING composition of softmax_hw across tiles of 8.
#
# This does NOT exist in RTL, firmware, or any test harness today (confirmed
# by inspection: tr_soc_ctrl_int.sv's SM_P1..SM_P4 FSM and
# tr_softmax_int_tb.sv both only process one independent 8-element tile per
# invocation; the real firmware path, tr_softmax_row() in tr_tensor.c, is
# pure CPU code -- a static LUT and plain loops, zero VPU register writes --
# and never touches softmax_hw at all). This is a bit-true MODEL of the
# intended design described by the hardware author: an outer online-softmax
# loop repeatedly calling the real N=8 softmax_hw primitive, with cross-tile
# max/sum rescaling.
#
# Algebraic basis: softmax_hw_ex() additionally exposes z = max_x + ln(S)
# (SM_P4's own internal sub_val2). Substituting the Pass-4 definition
# out_i = exp(x_i - z) shows exp(z) = Sum_i exp(x_i) for that tile's own
# elements in ABSOLUTE units -- i.e. z IS that tile's own log-partition
# value, whatever error the hardware's ln approximation already put into it.
# Merging tiles is then a plain logsumexp over their z values (the standard
# online-softmax recurrence, applied directly to z instead of separate
# (max, sum) pairs), followed by rescaling each tile's own already-computed
# output by exp(z_tile - z_global).
#
# MODELING CHOICE (flagged, not discovered fact): the cross-tile merge
# (logsumexp over z, and the optional final renormalize) is computed here in
# double-precision float, treating it as CONTROLLER/firmware-side
# orchestration -- consistent with how this codebase already runs other
# per-token orchestration (LayerNorm's mean/var, affine steps) in software
# rather than through the coarse VPU exp/ln backbone. Only each TILE's own
# softmax (the exp/normalize over its 8 elements) is the real, bit-exact
# hardware primitive. An all-backbone-precision merge (using the SAME coarse
# exp/ln primitives for the cross-tile step too) is a plausible alternative
# and would look strictly worse; not run here given the ambiguity in which
# the hardware author's description doesn't specify, and time budget --
# flagging this rather than silently picking one.
# ---------------------------------------------------------------------------
def streaming_softmax_hw(x_i8, renormalize=True):
    """Returns (probs, n_tile_calls, n_merges)."""
    n = len(x_i8)
    n_tiles = (n + 7) // 8
    tile_outs, zs, valid_lens = [], [], []
    for t in range(n_tiles):
        tile = x_i8[t * 8:(t + 1) * 8]
        vlen = len(tile)
        if vlen < 8:
            tile = np.concatenate([tile, np.full(8 - vlen, -128, dtype=np.int8)])
        out_t, z_t = softmax_hw_ex(tile)
        tile_outs.append(out_t)
        zs.append(z_t)
        valid_lens.append(vlen)
    # z is a raw int8 code in Q4.4 (same domain as x) -- must convert to real
    # units (divide by 16) before it's a valid argument to exp()/log(), same
    # as x itself is throughout this file. A code difference of 5 is a real
    # difference of 5/16 nats, not 5 nats.
    zs_real = np.array(zs, dtype=np.float64) * SOFTMAX_HW_IN_SCALE
    z_global = zs_real.max() + math.log(np.sum(np.exp(zs_real - zs_real.max())))
    out = []
    for t in range(n_tiles):
        rescale = math.exp(zs_real[t] - z_global)
        out.append(tile_outs[t][:valid_lens[t]].astype(np.float64) / 255.0 * rescale)
    out = np.concatenate(out)
    raw_mass = float(out.sum())
    if renormalize:
        out = out / raw_mass
    return out, raw_mass, n_tiles


def streaming_softmax_sweep(spreads=(2, 3, 5, 8, 10, 12, 15, 18, 20), lengths=(8, 32, 197, 2048),
                             n_trials=300, seed=2):
    """
    n=2048 added for LLM-scale per the request; ViT-Tiny's own measured
    operating spread is ~5-10 (same "nats"/real-unit convention as
    softmax_hw_sweep -- softmax_hw's native domain is Q4.4 real units, and
    since the underlying quantity is still natural-log probability either
    way, "spread in nats" is treated here as spread in that same real-unit
    domain fed directly to the tiles).
    """
    rng = np.random.default_rng(seed)
    rows = []
    for n in lengths:
        for spread in spreads:
            tvd_l, p95_l, maxpe_l, kl_l, mass_l, raw_mass_l = [], [], [], [], [], []
            for _ in range(n_trials):
                row = rng.uniform(-spread, 0, size=n)
                row[rng.integers(0, n)] = 0.0
                x_i8 = np.clip(np.round(row / SOFTMAX_HW_IN_SCALE), -128, 127).astype(np.int8)
                p_hw, raw_mass, _ = streaming_softmax_hw(x_i8, renormalize=True)
                real_vals = x_i8.astype(np.float64) * SOFTMAX_HW_IN_SCALE
                p_float = _float_softmax(real_vals)
                tvd = 0.5 * float(np.sum(np.abs(p_hw - p_float)))
                max_pe = float(np.max(np.abs(p_hw - p_float)))
                tvd_l.append(tvd)
                p95_l.append(tvd)
                maxpe_l.append(max_pe)
                kl_l.append(_kl_div(p_float, p_hw))
                mass_l.append(float(p_hw.sum()))
                raw_mass_l.append(raw_mass)
            rows.append({
                "n": n, "spread_nats": spread,
                "tvd_mean": float(np.mean(tvd_l)), "tvd_p95": float(np.percentile(p95_l, 95)),
                "max_prob_err": float(np.mean(maxpe_l)), "kl_div": float(np.mean(kl_l)),
                "output_mass_mean_renorm": float(np.mean(mass_l)), "output_mass_std_renorm": float(np.std(mass_l)),
                "output_mass_mean_naive": float(np.mean(raw_mass_l)), "output_mass_std_naive": float(np.std(raw_mass_l)),
                "n_tile_calls": (n + 7) // 8, "n_merges": max(0, (n + 7) // 8 - 1),
            })
    return rows


# ---------------------------------------------------------------------------
# Softmax -- softmax_hw (real RTL, fixed n=8, Q4.4 domain)
# ---------------------------------------------------------------------------
def softmax_hw_sweep(spreads_real=(0.0625, 0.125, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0,
                                    4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 16.0),
                      n_trials=300, seed=1):
    """
    softmax_hw is fixed to exactly n=8 (a hardware constraint, not a sweep
    choice) and its domain is Q4.4 real units (+-8), not raw nats -- spread
    here is in REAL units, covering the full representable range and a
    decade below/above it.
    """
    rng = np.random.default_rng(seed)
    n = 8
    rows = []
    for spread in spreads_real:
        tvd_list, p95_list, max_pe_list, kl_list, mass_z_list, frac_z_list, mass_list = [], [], [], [], [], [], []
        for _ in range(n_trials):
            row_real = rng.uniform(-spread, 0, size=n)
            row_real[rng.integers(0, n)] = 0.0
            row_i8 = np.clip(np.round(row_real / SOFTMAX_HW_IN_SCALE), -128, 127).astype(np.int8)
            hw_u8 = softmax_hw(row_i8)
            p_hw = hw_u8.astype(np.float64) * SOFTMAX_HW_OUT_SCALE
            real_vals = row_i8.astype(np.float64) * SOFTMAX_HW_IN_SCALE
            p_float = _float_softmax(real_vals)
            tvd = 0.5 * float(np.sum(np.abs(p_hw - p_float)))
            max_pe = float(np.max(np.abs(p_hw - p_float)))
            zeroed = hw_u8 == 0
            mass_zeroed = float(np.sum(p_float[zeroed])) if zeroed.any() else 0.0
            tvd_list.append(tvd)
            p95_list.append(tvd)
            max_pe_list.append(max_pe)
            kl_list.append(_kl_div(p_float, p_hw))
            mass_z_list.append(mass_zeroed)
            frac_z_list.append(float(np.mean(zeroed)))
            mass_list.append(float(p_hw.sum()))
        rows.append({
            "n": n, "spread_real_units": spread,
            "tvd_mean": float(np.mean(tvd_list)),
            "tvd_p95": float(np.percentile(p95_list, 95)),
            "max_prob_err": float(np.mean(max_pe_list)),
            "kl_div": float(np.mean(kl_list)),
            "mass_zeroed_frac": float(np.mean(mass_z_list)),
            "keys_zeroed_frac": float(np.mean(frac_z_list)),
            "total_mass_mean": float(np.mean(mass_list)),
            "total_mass_std": float(np.std(mass_list)),
        })
    return rows


# ---------------------------------------------------------------------------
# RMSNorm
# ---------------------------------------------------------------------------
def rmsnorm_sweep(sumsq_targets=None, n_trials=400, seed=0, hw_fn=None):
    """
    Sampled by target per-8-group Sigma x^2, log-spaced from ~floor/4 to
    ~10x the (hypothetical, since RMSNorm isn't actually deployed for
    ViT-Tiny -- see Section 3) operating max. The documented floor is
    ~3000 (known_issues.md); ViT-Tiny's own activations, IF routed through
    rmsnorm_hw, measure median Sigma x^2 ~13584 (see
    docs/vit_inference_completion_plan.md) -- used here as the stand-in
    "operating max" since no real RMSNorm-normalized checkpoint is
    available (Section 3).

    hw_fn: the primitive to test, defaults to rmsnorm_hw (real hardware).
    Pass rmsnorm_hw_signguard_fixed to characterize the proposed fix instead
    -- same sweep, same seed, same trial count, for a directly comparable
    before/after (see Part 5 of the ISCAS paper-support write-up).
    """
    if hw_fn is None:
        hw_fn = rmsnorm_hw
    floor = 3000.0
    operating_max = 13584.0
    lo, hi = floor / 4.0, operating_max * 10.0
    if sumsq_targets is None:
        sumsq_targets = np.geomspace(lo, hi, 22)
    rng = np.random.default_rng(seed)
    rows = []
    for target in sumsq_targets:
        errs = []
        for _ in range(n_trials):
            v = rng.normal(size=8)
            v = v / np.sqrt(np.sum(v ** 2)) * np.sqrt(target)
            x_i8 = np.clip(np.round(v), -127, 127).astype(np.int8)
            actual_sumsq = float(np.sum(x_i8.astype(np.int64) ** 2))
            rms = np.sqrt(actual_sumsq / 8.0)
            if rms < 1e-8:
                continue
            float_ratio = x_i8.astype(np.float64) / rms  # golden: x / rms(x)
            hw_i8 = hw_fn(x_i8)
            hw_ratio = hw_i8.astype(np.float64) * RMSNORM_OUT_SCALE
            err = hw_ratio - float_ratio
            errs.append((float(np.max(np.abs(err))), float(np.sqrt(np.mean(err ** 2))), actual_sumsq))
        if not errs:
            continue
        errs = np.array(errs)
        rows.append({
            "target_sumsq": round(float(target), 1),
            "actual_sumsq_mean": float(np.mean(errs[:, 2])),
            "rmse_mean": float(np.mean(errs[:, 1])),
            "maxabs_mean": float(np.mean(errs[:, 0])),
            "maxabs_p95": float(np.percentile(errs[:, 0], 95)),
        })
    return rows


def _write_csv(path, rows, fieldnames):
    with open(path, "w", newline="") as f:
        w = csvmod.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv-dir", default=None, help="directory to write gelu_error.csv, "
                    "softmax_error.csv, softmax_error_hw.csv, rmsnorm_error.csv into")
    args = ap.parse_args()

    gelu_rows, gelu_summary = gelu_sweep()
    print(f"GELU (exhaustive, 256 codes): max_abs_err={gelu_summary['max_abs_err']:.4f}  "
          f"mean_abs_err={gelu_summary['mean_abs_err']:.4f}  rmse={gelu_summary['rmse']:.4f}  "
          f"worst near x={gelu_summary['worst_x']:.3f} (region {gelu_summary['worst_x_region']})")

    softmax_row_rows = softmax_row_sweep()
    print("\nsoftmax_row (CPU/firmware, arbitrary length -- what ViT-Tiny attention uses):")
    for r in softmax_row_rows:
        print(f"  n={r['n']:4d} spread={r['spread_nats']:4d} nats  TVD_mean={r['tvd_mean']:.4f}  "
              f"KL(shape)={r['kl_div']:.4f}  keys_zeroed={r['keys_zeroed_frac']*100:.1f}%  "
              f"total_mass={r['total_mass_mean']:.4f}+-{r['total_mass_std']:.4f}")

    softmax_hw_rows = softmax_hw_sweep()
    print("\nsoftmax_hw (real RTL SM_P1..SM_P4, fixed n=8, Q4.4 domain):")
    for r in softmax_hw_rows:
        print(f"  spread={r['spread_real_units']:6.3f} (real units)  TVD_mean={r['tvd_mean']:.4f}  "
              f"KL(shape)={r['kl_div']:.4f}  keys_zeroed={r['keys_zeroed_frac']*100:.1f}%  "
              f"total_mass={r['total_mass_mean']:.4f}+-{r['total_mass_std']:.4f}")

    streaming_rows = streaming_softmax_sweep()
    print("\nstreaming softmax (bit-true MODEL of the intended design -- does not exist in RTL/firmware today):")
    for r in streaming_rows:
        print(f"  n={r['n']:5d} spread={r['spread_nats']:3d}  tiles={r['n_tile_calls']:4d}  "
              f"TVD_mean={r['tvd_mean']:.4f}  KL={r['kl_div']:.4f}  "
              f"mass(naive)={r['output_mass_mean_naive']:.4f}+-{r['output_mass_std_naive']:.4f}  "
              f"mass(renorm)={r['output_mass_mean_renorm']:.4f}")

    rmsnorm_rows = rmsnorm_sweep()
    print("\nRMSNorm (sampled by target per-8-group Sigma x^2, log-spaced):")
    for r in rmsnorm_rows:
        print(f"  target_sumsq={r['target_sumsq']:9.1f}  rmse_mean={r['rmse_mean']:.4f}  "
              f"maxabs_mean={r['maxabs_mean']:.4f}  maxabs_p95={r['maxabs_p95']:.4f}")

    if args.csv_dir:
        os.makedirs(args.csv_dir, exist_ok=True)
        _write_csv(os.path.join(args.csv_dir, "gelu_error.csv"), gelu_rows,
                   ["code", "x_value", "hw_out", "golden_out", "signed_err"])
        _write_csv(os.path.join(args.csv_dir, "softmax_error.csv"), softmax_row_rows,
                   ["n", "spread_nats", "tvd_mean", "tvd_p95", "max_prob_err", "kl_div",
                    "mass_zeroed_frac", "keys_zeroed_frac", "total_mass_mean", "total_mass_std"])
        _write_csv(os.path.join(args.csv_dir, "softmax_error_hw.csv"), softmax_hw_rows,
                   ["n", "spread_real_units", "tvd_mean", "tvd_p95", "max_prob_err", "kl_div",
                    "mass_zeroed_frac", "keys_zeroed_frac", "total_mass_mean", "total_mass_std"])
        _write_csv(os.path.join(args.csv_dir, "rmsnorm_error.csv"), rmsnorm_rows,
                   ["target_sumsq", "actual_sumsq_mean", "rmse_mean", "maxabs_mean", "maxabs_p95"])
        _write_csv(os.path.join(args.csv_dir, "streaming_softmax_error.csv"), streaming_rows,
                   ["n", "spread_nats", "tvd_mean", "tvd_p95", "max_prob_err", "kl_div",
                    "output_mass_mean_renorm", "output_mass_std_renorm",
                    "output_mass_mean_naive", "output_mass_std_naive", "n_tile_calls", "n_merges"])
        print(f"\nWrote CSVs to {args.csv_dir}")


if __name__ == "__main__":
    main()
