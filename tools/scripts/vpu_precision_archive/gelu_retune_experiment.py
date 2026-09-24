#!/usr/bin/env python3
"""
tools/scripts/vpu_precision_archive/gelu_retune_experiment.py — is the GELU LUT's residual
error (see gelu_error.csv) fixable by retuning the alpha_stabilizer's
coefficient table alone, or does it need wider arithmetic?

Reuses the EXACT exp/ln backbone primitives the real hardware model uses
(gelu_exp_q44 / tr_new_ln_scalar, via tools/infra/tr_math_hw.py's exposed
wrappers) to reimplement gelu_hw_scalar's full alpha_stabilizer -> exp -> ln
-> exp -> multiply chain in Python, parametrized by the alpha lookup table.
Verified bit-exact against gelu_hw() using the CURRENT 4-region table before
trusting it for retuned tables (see this file's __main__ sanity check).

Current hardware (confirmed by RTL inspection, both
src/ips/tr_ptq/rtl_bb/alpha_stabilizer/alpha_stabilizer.sv and the
production src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/peripheral_modules/
alpha_stabilizer.sv compute the same 4 magnitude regions):
  |x| in [0,1): alpha=1.6875 (27/16)   |x| in [1,2): alpha=1.625  (26/16)
  |x| in [2,3): alpha=1.5625 (25/16)   |x| in [3,inf): alpha=1.5  (24/16)

"Archival" comparison point (per request): 10 segments uniformly spaced over
[-5,5], mirrored for negative x -- interpreted as 5 magnitude regions over
[0,5) (each width 1.0, matching the current design's magnitude-indexed
structure) since alpha only ever depends on |x| in this architecture; "10"
counts positive+mirrored-negative. Region [4,5) is new here (current design
has no region between [3,inf) at width-1 granularity); [5,inf) reuses the
final segment's alpha (same convention as current design's [3,inf) catch-all).
Per-segment alpha chosen to minimize MSE of x*sigmoid(alpha*x) vs exact GELU
over that segment (excludes int8 quantization -- captures a fair "table
alone" comparison of the two schemes' underlying approximation quality; the
bit-exact 256-code sweep below re-applies real Q4.4 quantization on top of
each table for the actual reported numbers).
"""
import math
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from infra.tr_math_hw import rmsnorm_exp_pass, rmsnorm_ln_pass, gelu_hw  # noqa: E402

HW_GELU_SCALE = 1.0 / 16.0
CURRENT_REGIONS = [(1.0, 27 / 16), (2.0, 26 / 16), (3.0, 25 / 16), (999.0, 24 / 16)]


def _float_gelu(x):
    return x * 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def gelu_bitexact(x_i8, alpha_regions):
    """Bit-exact replica of gelu_hw_scalar, alpha table swapped in. Verified
    (see __main__) to reproduce gelu_hw() exactly when given CURRENT_REGIONS."""
    out = np.empty_like(x_i8)
    for idx in range(len(x_i8)):
        xi = int(x_i8[idx])
        absx16 = abs(xi)
        alpha_q44 = round(alpha_regions[-1][1] * 16)
        for ub_real, a_real in alpha_regions:
            if absx16 < ub_real * 16:
                alpha_q44 = round(a_real * 16)
                break
        x_mult = xi * alpha_q44
        if x_mult > 2032:
            x_scaled = 127
        elif x_mult < -2048:
            x_scaled = -128
        else:
            x_scaled = x_mult >> 4
        alpha_out = -x_scaled if x_scaled > 0 else x_scaled
        alpha_out = max(-128, min(127, alpha_out))
        E = rmsnorm_exp_pass(alpha_out)
        pre_ln = E + 16
        ln_q44 = max(-128, min(127, rmsnorm_ln_pass(pre_ln)))
        neg_ln = max(-128, min(127, -ln_q44))
        recip = rmsnorm_exp_pass(neg_ln)
        sigma = (16 - recip) if xi < 0 else recip
        product = xi * sigma
        out[idx] = product >> 4
    return out.astype(np.int8)


def gelu_idealized(x_i8, alpha_regions, out_frac_bits):
    """
    IDEALIZED, not bit-exact: computes x*sigmoid(alpha*x) in double precision
    (no Q4.4 rounding in the exp/ln chain itself -- the real backbone is
    hardwired to 4 fractional bits; a true Q4.6/Q4.8 hardware redesign would
    need a finer exp/ln LUT+interpolation structure throughout, not just a
    wider final register, and re-deriving that K-map-based interpolation
    logic at higher precision is outside this experiment's scope). Only the
    FINAL output is quantized, to out_frac_bits. This is an optimistic upper
    bound on "does wider output alone help" -- see the written summary.
    """
    out = np.empty(len(x_i8), dtype=np.float64)
    scale = 2.0 ** (-out_frac_bits)
    for idx in range(len(x_i8)):
        xr = float(x_i8[idx]) * HW_GELU_SCALE
        absx = abs(xr)
        alpha = alpha_regions[-1][1]
        for ub_real, a_real in alpha_regions:
            if absx < ub_real:
                alpha = a_real
                break
        z = alpha * xr
        sig = 1.0 / (1.0 + math.exp(-z))
        y = xr * sig
        out[idx] = round(y / scale) * scale
    return out


def optimal_alpha_regions(boundaries):
    """boundaries: list of region upper edges, e.g. [1,2,3,4,5,inf].
    Returns [(upper_bound, alpha)] minimizing MSE of x*sigmoid(alpha*x) vs
    exact GELU over each [prev_bound, bound) segment, sampled densely."""
    regions = []
    lo = 0.0
    for hi in boundaries:
        hi_sample = min(hi, 8.0)
        xs = np.linspace(lo, hi_sample, 400)
        golden = np.array([_float_gelu(x) for x in xs])

        def mse(alpha):
            sig = 1.0 / (1.0 + np.exp(-alpha * xs))
            approx = xs * sig
            return float(np.mean((approx - golden) ** 2))

        # coarse-then-fine grid search (1D, well-behaved unimodal objective
        # here -- no need for scipy)
        best_a, best_mse = 1.702, mse(1.702)
        for a in np.linspace(0.5, 4.0, 351):
            m = mse(a)
            if m < best_mse:
                best_mse, best_a = m, a
        for a in np.linspace(best_a - 0.01, best_a + 0.01, 201):
            m = mse(a)
            if m < best_mse:
                best_mse, best_a = m, a
        regions.append((hi, float(best_a)))
        lo = hi
    return regions


def characterize(name, out_i8_or_real, out_is_int8=True, frac_bits=4):
    x_i8 = np.arange(-128, 128, dtype=np.int8)
    x_real = x_i8.astype(np.float64) * HW_GELU_SCALE
    golden = np.array([_float_gelu(x) for x in x_real])
    if out_is_int8:
        hw_real = out_i8_or_real.astype(np.float64) * (2.0 ** (-frac_bits))
    else:
        hw_real = out_i8_or_real
    err = hw_real - golden
    return {
        "name": name,
        "segments": None,
        "output_format": f"Q4.{frac_bits}",
        "max_abs_err": float(np.max(np.abs(err))),
        "rmse": float(np.sqrt(np.mean(err ** 2))),
        "mean_abs_err": float(np.mean(np.abs(err))),
    }, x_real, hw_real, golden, err


if __name__ == "__main__":
    x_i8 = np.arange(-128, 128, dtype=np.int8)

    # sanity: reproduce gelu_hw exactly
    recon = gelu_bitexact(x_i8, CURRENT_REGIONS)
    hw = gelu_hw(x_i8)
    assert np.array_equal(recon, hw.astype(np.int8)), "bit-exact reproduction FAILED"
    print("Sanity check: bit-exact reproduction of gelu_hw with current 4-region table: PASS")

    rows = []

    # Variant 1: current hardware, as-is (baseline, for reference)
    summ, *_ = characterize("current_4region_Q4.4", hw)
    summ["segments"] = 4
    rows.append(summ)

    # Variant 2: archival 5-magnitude-region ("10 segments, mirrored") retune,
    # SAME Q4.4 arithmetic -- a true bit-exact coefficient-table-only change.
    archival_regions = optimal_alpha_regions([1, 2, 3, 4, 5])
    print("Archival-style optimal alpha per region (MSE-minimized, float, pre-quantization):",
          [(f"<{b}", round(a, 4)) for b, a in archival_regions])
    out2 = gelu_bitexact(x_i8, archival_regions)
    summ2, *_ = characterize("archival_5region_Q4.4_coeffonly", out2)
    summ2["segments"] = 10
    rows.append(summ2)

    # Variant 3/4: idealized wider output, CURRENT 4-region alpha table
    for frac_bits, label in [(6, "current_4region_idealizedQ4.6"), (8, "current_4region_idealizedQ4.8")]:
        out_r = gelu_idealized(x_i8, CURRENT_REGIONS, frac_bits)
        summ_r, *_ = characterize(label, out_r, out_is_int8=False, frac_bits=frac_bits)
        summ_r["segments"] = 4
        rows.append(summ_r)

    # Variant 5/6: idealized wider output, ARCHIVAL 5-region alpha table (both fixes combined)
    for frac_bits, label in [(6, "archival_5region_idealizedQ4.6"), (8, "archival_5region_idealizedQ4.8")]:
        out_r = gelu_idealized(x_i8, archival_regions, frac_bits)
        summ_r, *_ = characterize(label, out_r, out_is_int8=False, frac_bits=frac_bits)
        summ_r["segments"] = 10
        rows.append(summ_r)

    print(f"\n{'variant':38s} {'segments':>9s} {'out_fmt':>8s} {'max|err|':>10s} {'rmse':>8s} {'mean|err|':>10s}")
    for r in rows:
        print(f"{r['name']:38s} {r['segments']:9d} {r['output_format']:>8s} "
              f"{r['max_abs_err']:10.4f} {r['rmse']:8.4f} {r['mean_abs_err']:10.4f}")

    import csv as csvmod
    out_path = os.path.join(ROOT, "docs", "iscas_paper_support", "gelu_error_retuned.csv")
    with open(out_path, "w", newline="") as f:
        w = csvmod.DictWriter(f, fieldnames=["name", "segments", "output_format", "max_abs_err", "rmse", "mean_abs_err"])
        w.writeheader()
        for r in rows:
            w.writerow(r)
    print(f"\nWrote {out_path}")
