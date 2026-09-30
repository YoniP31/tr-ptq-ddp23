#!/usr/bin/env python3
"""
tools/scripts/vpu_precision/ibert_function_accuracy.py — numerical accuracy
of the I-BERT baseline standalone units (ibert_gelu, ibert_softmax,
ibert_rmsnorm) against exact float golden references, mirroring
vpu_precision_archive/hw_function_accuracy.py's methodology exactly (same
sweep parameters, trial counts and seeds where the domains match) so the
two comparison points -- I-BERT's own paper-algorithm baseline vs this
project's shared exp/log Taylor-Region backbone -- are read off the same
axes.

The three per-function models below (ibert_gelu_golden/ibert_softmax_golden/
ibert_rmsnorm_golden) are direct ports of
src/ips/tr_ptq/tb_baseline/ibert_baseline/ibert_{gelu,softmax,rmsnorm}/
gen_{gelu,softmax,rmsnorm}_golden.py -- themselves bit-true models of
ibert_{gelu,softmax,rmsnorm}.sv, Xcelium-verified exact-match (556/556,
406/406, 510/510) against the real RTL. Domains:
  - ibert_gelu: Q4.4, exhaustive over all 256 int8 codes -- same as gelu_hw.
  - ibert_softmax: Q4.4 input / Q0.8 unsigned output, FIXED n=8 (a hardware
    constraint of this baseline, same as softmax_hw) -- swept the same way
    as softmax_hw_sweep (spread in real Q4.4 units, not raw nats).
  - ibert_rmsnorm: Q4.4, fixed n=8 -- swept the same way as rmsnorm_sweep
    (sampled by target per-8-group Sigma x^2, log-spaced).

Usage:
  python3 tools/scripts/vpu_precision/ibert_function_accuracy.py --csv-dir out/
"""
import argparse
import csv as csvmod
import math
import os

import numpy as np

Q44_SCALE = 1.0 / 16.0            # Q4.4 real-unit scale, shared by all three
SOFTMAX_OUT_SCALE = 1.0 / 255.0   # Q0.8 unsigned -> [0,1]
KL_EPS = 1e-6


# ---------------------------------------------------------------------------
# Bit-true I-BERT baseline models (ported from ibert_baseline's own
# Xcelium-verified gen_*_golden.py; see module docstring)
# ---------------------------------------------------------------------------
def _round_shift(val, shift):
    return (val + (1 << (shift - 1))) >> shift


_GELU_K1, _GELU_K1_SHIFT = 2897, 8
_GELU_CLIP_T = 453
_GELU_B_CODE = -453
_GELU_A_CODE = -74
_GELU_A_SHIFT = 16
_GELU_ONE_Q8 = 256
_GELU_Y_SHIFT = 9


def ibert_gelu_golden(x_code):
    t_code = _round_shift(x_code * _GELU_K1, _GELU_K1_SHIFT)
    qsgn = t_code < 0
    q_abs = min(abs(t_code), _GELU_CLIP_T)
    delta = q_abs + _GELU_B_CODE
    delta_sq = delta * delta
    erf_partial = _round_shift(_GELU_A_CODE * delta_sq, _GELU_A_SHIFT)
    erf_pos = erf_partial + _GELU_ONE_Q8
    erf = -erf_pos if qsgn else erf_pos
    one_plus_erf = erf + _GELU_ONE_Q8
    y_raw = _round_shift(x_code * one_plus_erf, _GELU_Y_SHIFT)
    return max(-128, min(127, y_raw))


_SM_QLN2, _SM_QB, _SM_QC = 11, 21, 245


def ibert_softmax_golden(x):
    x = np.asarray(x, dtype=np.int64)
    max_x = int(np.max(x))
    exp_code = []
    for xi in x:
        diff = int(xi) - max_x
        z = (-diff) // _SM_QLN2
        qp = diff + z * _SM_QLN2
        delta = qp + _SM_QB
        delta_sq = delta * delta
        qout = delta_sq + _SM_QC
        exp_code.append(qout >> z)
    total = sum(exp_code)
    out = []
    for e in exp_code:
        dividend = (e << 8) + (total >> 1)
        q = dividend // total
        out.append(min(255, q))
    return np.array(out, dtype=np.int64)


_RMS_N, _RMS_W, _RMS_MAX_ITERS = 8, 8, 16


def _ibert_i_sqrt(n):
    if n == 0:
        return 0
    bits = n.bit_length()
    ceil_half = (bits + 1) >> 1
    x = 1 << ceil_half
    for _ in range(_RMS_MAX_ITERS):
        q = n // x
        x_next = (x + q) >> 1
        if x_next >= x:
            return x
        x = x_next
    return x


def ibert_rmsnorm_golden(x_in):
    x = np.asarray(x_in, dtype=np.int64)
    sum_sq = int(np.sum(x * x))
    mean_sq = sum_sq >> 3
    rms_code = _ibert_i_sqrt(mean_sq)
    if rms_code == 0:
        return np.zeros(_RMS_N, dtype=np.int64)
    out = []
    for xi in x_in:
        abs_x = abs(int(xi))
        dividend = (abs_x << 4) + (rms_code >> 1)
        q = dividend // rms_code
        q_clip = min(q, (1 << (_RMS_W - 1)) - 1)
        out.append(-q_clip if xi < 0 else q_clip)
    return np.array(out, dtype=np.int64)


# ---------------------------------------------------------------------------
# Exact float references
# ---------------------------------------------------------------------------
def _float_gelu(x):
    return x * 0.5 * (1.0 + np.vectorize(math.erf)(x / math.sqrt(2.0)))


def _float_softmax(real_vals):
    x = np.asarray(real_vals, dtype=np.float64)
    e = np.exp(x - x.max())
    return e / e.sum()


def _kl_div(p_float, p_hw):
    """KL(float || hw), shape-only: p_hw is renormalized to sum to 1 first
    (see hw_function_accuracy.py's _kl_div for the full rationale)."""
    total = p_hw.sum()
    p_hw_norm = p_hw / total if total > 0 else p_hw
    p_hw_safe = np.maximum(p_hw_norm, KL_EPS)
    mask = p_float > 0
    return float(np.sum(p_float[mask] * np.log(p_float[mask] / p_hw_safe[mask])))


# ---------------------------------------------------------------------------
# GELU -- exhaustive over all 256 int8 codes, Q4.4
# ---------------------------------------------------------------------------
def gelu_sweep():
    x_i8 = np.arange(-128, 128, dtype=np.int64)
    x_real = x_i8.astype(np.float64) * Q44_SCALE
    hw_i8 = np.array([ibert_gelu_golden(int(c)) for c in x_i8], dtype=np.int64)
    hw_real = hw_i8.astype(np.float64) * Q44_SCALE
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
# Softmax -- fixed n=8, Q4.4 domain, same spread sweep as softmax_hw_sweep
# ---------------------------------------------------------------------------
def softmax_sweep(spreads_real=(0.0625, 0.125, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0,
                                  4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 16.0),
                   n_trials=300, seed=1):
    rng = np.random.default_rng(seed)
    n = 8
    rows = []
    for spread in spreads_real:
        tvd_list, p95_list, max_pe_list, kl_list, mass_z_list, frac_z_list, mass_list = [], [], [], [], [], [], []
        for _ in range(n_trials):
            row_real = rng.uniform(-spread, 0, size=n)
            row_real[rng.integers(0, n)] = 0.0
            row_i8 = np.clip(np.round(row_real / Q44_SCALE), -128, 127).astype(np.int64)
            hw_u8 = ibert_softmax_golden(row_i8)
            p_hw = hw_u8.astype(np.float64) * SOFTMAX_OUT_SCALE
            real_vals = row_i8.astype(np.float64) * Q44_SCALE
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
# RMSNorm -- sampled by target per-8-group Sigma x^2, log-spaced, same
# floor/operating_max convention as rmsnorm_sweep
# ---------------------------------------------------------------------------
def rmsnorm_sweep(sumsq_targets=None, n_trials=400, seed=0):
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
            x_i8 = np.clip(np.round(v), -127, 127).astype(np.int64)
            actual_sumsq = float(np.sum(x_i8 ** 2))
            rms = np.sqrt(actual_sumsq / 8.0)
            if rms < 1e-8:
                continue
            float_ratio = x_i8.astype(np.float64) / rms
            hw_i8 = ibert_rmsnorm_golden(x_i8)
            hw_ratio = hw_i8.astype(np.float64) * Q44_SCALE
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
    ap.add_argument("--csv-dir", default=None, help="directory to write ibert_gelu_error.csv, "
                    "ibert_softmax_error.csv, ibert_rmsnorm_error.csv into")
    args = ap.parse_args()

    gelu_rows, gelu_summary = gelu_sweep()
    print(f"ibert_gelu (exhaustive, 256 codes): max_abs_err={gelu_summary['max_abs_err']:.4f}  "
          f"mean_abs_err={gelu_summary['mean_abs_err']:.4f}  rmse={gelu_summary['rmse']:.4f}  "
          f"worst near x={gelu_summary['worst_x']:.3f} (region {gelu_summary['worst_x_region']})")

    softmax_rows = softmax_sweep()
    print("\nibert_softmax (fixed n=8, Q4.4 domain):")
    for r in softmax_rows:
        print(f"  spread={r['spread_real_units']:6.3f} (real units)  TVD_mean={r['tvd_mean']:.4f}  "
              f"KL(shape)={r['kl_div']:.4f}  keys_zeroed={r['keys_zeroed_frac']*100:.1f}%  "
              f"total_mass={r['total_mass_mean']:.4f}+-{r['total_mass_std']:.4f}")

    rmsnorm_rows = rmsnorm_sweep()
    print("\nibert_rmsnorm (sampled by target per-8-group Sigma x^2, log-spaced):")
    for r in rmsnorm_rows:
        print(f"  target_sumsq={r['target_sumsq']:9.1f}  rmse_mean={r['rmse_mean']:.4f}  "
              f"maxabs_mean={r['maxabs_mean']:.4f}  maxabs_p95={r['maxabs_p95']:.4f}")

    if args.csv_dir:
        os.makedirs(args.csv_dir, exist_ok=True)
        _write_csv(os.path.join(args.csv_dir, "ibert_gelu_error.csv"), gelu_rows,
                   ["code", "x_value", "hw_out", "golden_out", "signed_err"])
        _write_csv(os.path.join(args.csv_dir, "ibert_softmax_error.csv"), softmax_rows,
                   ["n", "spread_real_units", "tvd_mean", "tvd_p95", "max_prob_err", "kl_div",
                    "mass_zeroed_frac", "keys_zeroed_frac", "total_mass_mean", "total_mass_std"])
        _write_csv(os.path.join(args.csv_dir, "ibert_rmsnorm_error.csv"), rmsnorm_rows,
                   ["target_sumsq", "actual_sumsq_mean", "rmse_mean", "maxabs_mean", "maxabs_p95"])
        print(f"\nWrote CSVs to {args.csv_dir}")


if __name__ == "__main__":
    main()
