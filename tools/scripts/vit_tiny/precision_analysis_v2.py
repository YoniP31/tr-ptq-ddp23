#!/usr/bin/env python3
"""
tools/scripts/vit_tiny/precision_analysis_v2.py -- second follow-up round on
top of precision_analysis.py, addressing 6 specific items about which
(int_bits, frac_w) points are worth building. Python-only, no RTL touched.

Reuses precision_sweep.py's validated building blocks and
precision_analysis.py's exact-math references / range-native functions.
"""
import csv as csvmod
import itertools
import math
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.dirname(__file__))

import precision_sweep as ps  # noqa: E402
import precision_analysis as pa  # noqa: E402

OUT_DIR = os.path.join(os.path.dirname(__file__), "precision_analysis_out")
os.makedirs(OUT_DIR, exist_ok=True)


def write_csv(path, rows, fieldnames):
    with open(path, "w", newline="") as f:
        w = csvmod.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    print(f"wrote {path} ({len(rows)} rows)")


# =============================================================================
# ITEM 1 -- range test with the reference computed on the UNCLIPPED float
# input (the previous range_sweep computed "exact" on the config's own
# clipped input, hiding input-clipping error entirely).
# =============================================================================
def range_sweep_unclipped_ref(configs, n_vec=1500, vec_len=8, seed=3):
    distributions = ["uniform", "gauss4", "gauss16", "gauss_outlier"]
    mag_bins = [(0, 8), (8, 32), (32, 128), (128, 512), (512, 2048), (2048, 1e18)]
    rows = []
    for dist in distributions:
        real_vecs = pa.gen_distribution(dist, n_vec, vec_len, seed)
        for name, int_bits, frac_w in configs:
            io_lo, io_hi = -(1 << (int_bits + 3)), (1 << (int_bits + 3)) - 1
            bin_acc = {b: {"g": [], "r": [], "s": []} for b in mag_bins}

            for row in real_vecs:
                # UNCLIPPED exact reference from the raw float sample --
                # this is the fix: item 1's original bug quantized+clipped
                # the input FIRST, then computed "exact" on that already-
                # clipped value, so a config's own clipping loss never
                # showed up as error against its own reference.
                gexact = np.array([pa.gelu_exact(v) for v in row])
                rexact = pa.rmsnorm_exact(row)
                sexact = pa.softmax_exact(row)

                codes = np.clip(np.round(row * 16.0), io_lo, io_hi).astype(np.int64)
                g = pa.gelu_precision_range(codes, int_bits, frac_w).astype(np.float64) / 16.0
                r = pa.rmsnorm_precision_range(codes, int_bits, frac_w).astype(np.float64) / 16.0
                s = pa.softmax_precision_range(codes, int_bits, frac_w).astype(np.float64) / 255.0

                maxabs_vec = float(np.max(np.abs(row)))  # bin by the TRUE (unclipped) magnitude
                for lo_m, hi_m in mag_bins:
                    if lo_m <= maxabs_vec < hi_m:
                        bin_acc[(lo_m, hi_m)]["g"].append(np.mean((g - gexact) ** 2))
                        bin_acc[(lo_m, hi_m)]["r"].append(np.mean((r - rexact) ** 2))
                        bin_acc[(lo_m, hi_m)]["s"].append(np.mean((s - sexact) ** 2))
                        break

            for (lo_m, hi_m), acc in bin_acc.items():
                for op, key in [("gelu", "g"), ("rmsnorm", "r"), ("softmax", "s")]:
                    if not acc[key]:
                        continue
                    mse = float(np.mean(acc[key]))
                    rows.append({
                        "operator": op, "config": name, "distribution": dist,
                        "mag_bin_lo": lo_m, "mag_bin_hi": hi_m if hi_m < 1e17 else "inf",
                        "n": len(acc[key]), "mse": mse, "rmse": math.sqrt(mse),
                    })
    return rows


# =============================================================================
# ITEM 2 -- softmax headroom: is the Q4.4-vs-Q6.4 gap the sub_val2 clamp?
# =============================================================================
def softmax_z_widened(x_i8, z_extra_bits):
    """Q4.4 EVERYWHERE (exp/ln backbone, anchors, frac_w=4, n_anchors=8)
    except the clip bound applied to ln_S/sub_val2 (the 'z path'), which
    gets z_extra_bits of extra INTEGER headroom. d2's own clip is left
    generously wide (not the thing under test -- the anchor table already
    saturates exp() to 0 beyond magnitude 8 regardless of d2's clip bound,
    so widening d2's clip separately wouldn't isolate the z-path hypothesis)."""
    int_bits, frac_w = 4, 4
    n_anchors, anchor_q_bits = 8, 8
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    scale = 1 << frac_w

    max_x = int(np.max(x_i8))
    S = 0
    for i in range(8):
        d = max(-128, min(127, int(x_i8[i]) - max_x))
        d_wide = round((d / 16.0) * scale)
        S += ps._tr_exp_eval_raw(d_wide, frac_w, anchors, anchor_q_bits)
    slice16 = (S >> anchor_q_bits) & 0xFFFFFFFFFFFFFFFF

    z_int_bits = int_bits + z_extra_bits
    lo, hi = -(1 << (z_int_bits + frac_w - 1)), (1 << (z_int_bits + frac_w - 1)) - 1
    ln_S = ps._tr_ln_eval(max(slice16, 0), frac_w, z_int_bits + frac_w)
    ln_S = max(lo, min(hi, ln_S))
    max_x_wide = round((max_x / 16.0) * scale)
    sub_val2 = max(lo, min(hi, max_x_wide + ln_S))

    out = np.empty(8, dtype=np.int64)
    d2_lo, d2_hi = -(1 << 20), (1 << 20) - 1
    for i in range(8):
        d2_wide = round((int(x_i8[i]) / 16.0) * scale) - sub_val2
        d2_wide = max(d2_lo, min(d2_hi, d2_wide))
        raw = ps._tr_exp_eval_raw(d2_wide, frac_w, anchors, anchor_q_bits)
        shifted = raw >> (anchor_q_bits + frac_w - 8)
        out[i] = max(0, min(255, shifted))
    return out, sub_val2 / float(scale)  # also return the real-valued z


def softmax_headroom_test(n_trials=3000, seed=4):
    rng = np.random.default_rng(seed)
    xs = [rng.integers(-127, 128, size=8, dtype=np.int8) for _ in range(n_trials)]

    baseline = np.stack([ps.softmax_precision(x, 4, 4) for x in xs]).astype(np.int64)
    z_reals, max_x_reals = [], []
    widened = {}
    for extra in [0, 1, 2, 3]:
        outs, zs = [], []
        for x in xs:
            o, z = softmax_z_widened(x, extra)
            outs.append(o)
            zs.append(z)
        widened[extra] = np.stack(outs).astype(np.int64)
        if extra == 3:  # extra=3 headroom is generous enough to be "the true z"
            z_reals = zs

    max_x_reals = [int(np.max(x)) / 16.0 for x in xs]

    # (a) diff vs baseline at each z_extra_bits
    diff_counts = {}
    for extra in [0, 1, 2, 3]:
        n_diff = int(np.sum(np.any(widened[extra] != baseline, axis=1)))
        max_abs = int(np.max(np.abs(widened[extra].astype(int) - baseline.astype(int))))
        diff_counts[extra] = {"n_vectors_differing": n_diff, "frac_differing": n_diff / n_trials, "max_abs_lsb": max_abs}

    # (b) restrict to vectors where max_x + ln_S (real, from the extra=3
    # generous-headroom pass, used as ground truth for whether Q4.4's own
    # sub_val2 range [-8,7.9375] would have clamped) is in range
    in_range_mask = [abs(z) < 7.94 for z in z_reals]
    n_in_range = sum(in_range_mask)
    n_identical_in_range = sum(
        1 for i in range(n_trials) if in_range_mask[i] and np.array_equal(widened[3][i], baseline[i])
    )
    n_out_range = n_trials - n_in_range
    n_identical_out_range = sum(
        1 for i in range(n_trials) if (not in_range_mask[i]) and np.array_equal(widened[3][i], baseline[i])
    )

    # (c) error vs max_x -- bin baseline's disagreement with the widened
    # (extra=3, generous-headroom) reference by max_x
    mag_bins = [(0, 2), (2, 4), (4, 6), (6, 8)]
    err_by_maxx = []
    for lo_m, hi_m in mag_bins:
        idxs = [i for i in range(n_trials) if lo_m <= max_x_reals[i] < hi_m]
        if not idxs:
            continue
        diffs = [np.max(np.abs(baseline[i].astype(int) - widened[3][i].astype(int))) for i in idxs]
        err_by_maxx.append({"max_x_lo": lo_m, "max_x_hi": hi_m, "n": len(idxs),
                             "mean_max_abs_lsb_vs_widened": float(np.mean(diffs)),
                             "frac_differing": float(np.mean([d > 0 for d in diffs]))})

    return {
        "diff_vs_baseline_by_extra_bits": diff_counts,
        "n_in_range_zltn7_94": n_in_range,
        "frac_identical_in_range": n_identical_in_range / n_in_range if n_in_range else None,
        "n_out_of_range": n_out_range,
        "frac_identical_out_of_range": n_identical_out_range / n_out_range if n_out_range else None,
        "err_by_max_x": err_by_maxx,
    }


# =============================================================================
# ITEM 3 -- grid over (int_bits, frac_w) in {4,5,6}x{4,5,6}
# =============================================================================
GRID = [(f"Q{ib}.{fw}", ib, fw) for ib in (4, 5, 6) for fw in (4, 5, 6)]


def grid_sweep(n_vec=1500, vec_len=8, seed=5):
    distributions = ["uniform", "gauss4", "gauss_outlier"]
    rows = []
    for dist in distributions:
        real_vecs = pa.gen_distribution(dist, n_vec, vec_len, seed)
        gexact_all = np.array([[pa.gelu_exact(v) for v in row] for row in real_vecs])
        rexact_all = np.array([pa.rmsnorm_exact(row) for row in real_vecs])
        sexact_all = np.array([pa.softmax_exact(row) for row in real_vecs])

        for name, int_bits, frac_w in GRID:
            io_lo, io_hi = -(1 << (int_bits + 3)), (1 << (int_bits + 3)) - 1
            g_out, r_out, s_out = [], [], []
            tvd_renorm = []
            for i, row in enumerate(real_vecs):
                codes = np.clip(np.round(row * 16.0), io_lo, io_hi).astype(np.int64)
                g = pa.gelu_precision_range(codes, int_bits, frac_w).astype(np.float64) / 16.0
                r = pa.rmsnorm_precision_range(codes, int_bits, frac_w).astype(np.float64) / 16.0
                s = pa.softmax_precision_range(codes, int_bits, frac_w).astype(np.float64) / 255.0
                g_out.append(g)
                r_out.append(r)
                s_out.append(s)
                s_renorm = s / max(s.sum(), 1e-12)
                tvd_renorm.append(pa.tvd(s_renorm, sexact_all[i]))

            g_out = np.array(g_out)
            r_out = np.array(r_out)
            s_out = np.array(s_out)
            g_rmse = float(np.sqrt(np.mean((g_out - gexact_all) ** 2)))
            r_rmse = float(np.sqrt(np.mean((r_out - rexact_all) ** 2)))
            s_rmse = float(np.sqrt(np.mean((s_out - sexact_all) ** 2)))
            rows.append({
                "config": name, "int_bits": int_bits, "frac_w": frac_w, "width": int_bits + frac_w,
                "distribution": dist,
                "gelu_rmse_exact": g_rmse, "rmsnorm_rmse_exact": r_rmse, "softmax_rmse_exact": s_rmse,
                "softmax_tvd_renorm_mean": float(np.mean(tvd_renorm)),
            })
    return rows


# =============================================================================
# ITEM 4a -- GELU: re-optimize the 4 alpha coefficients (and a 10-region
# variant) at each precision against exact GELU, via integer coordinate
# descent on the quantized coefficient codes (since the real degree of
# freedom is the QUANTIZED value, not a continuous one).
# =============================================================================
def _gelu_eval_all_codes(int_bits, frac_w, region_bounds, region_coef_codes):
    """region_bounds: list of upper |x| bounds (floats, real units).
    region_coef_codes: parallel list of INTEGER coefficient codes in units
    of 1/scale (scale=1<<frac_w). Evaluates all 256 int8 codes."""
    scale = 1 << frac_w
    one = scale
    n_anchors = max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1

    out = np.empty(256, dtype=np.float64)
    for idx, x in enumerate(range(-128, 128)):
        x_real = x / 16.0
        absx = abs(x_real)
        coef_code = region_coef_codes[-1]
        for ub, cc in zip(region_bounds, region_coef_codes):
            if absx < ub:
                coef_code = cc
                break
        x_wide = round(x_real * scale)
        product = x_wide * coef_code
        x_scaled = product >> frac_w
        alpha = -abs(max(lo, min(hi, x_scaled)))

        E = ps._tr_exp_eval(alpha, frac_w, anchors, anchor_q_bits)
        pre_ln = E + one
        ln_val = ps._tr_ln_eval(pre_ln, frac_w, int_bits + frac_w)
        neg_ln = max(lo, min(hi, -ln_val))
        recip = ps._tr_exp_eval(neg_ln, frac_w, anchors, anchor_q_bits)
        sigma = (one - recip) if x < 0 else recip
        product2 = x * sigma
        y = product2 >> frac_w
        out[idx] = max(-128, min(127, y)) / 16.0
    return out


def _optimize_alpha_coeffs(int_bits, frac_w, region_bounds, init_coef_codes, n_iters=4):
    """Coordinate descent: for each region, scan nearby integer codes and
    keep whichever minimizes RMSE vs exact GELU over all 256 codes."""
    codes = np.arange(-128, 128, dtype=np.int8)
    real_x = codes.astype(np.float64) / 16.0
    exact_ref = np.array([pa.gelu_exact(v) for v in real_x])

    coef_codes = list(init_coef_codes)
    scale = 1 << frac_w

    def rmse_of(cc):
        out = _gelu_eval_all_codes(int_bits, frac_w, region_bounds, cc)
        return float(np.sqrt(np.mean((out - exact_ref) ** 2)))

    best_rmse = rmse_of(coef_codes)
    for _ in range(n_iters):
        improved = False
        for r in range(len(coef_codes)):
            best_local = coef_codes[r]
            for delta in range(-max(4, scale // 4), max(4, scale // 4) + 1):
                trial = list(coef_codes)
                trial[r] = coef_codes[r] + delta
                if trial[r] <= 0:
                    continue
                rmse = rmse_of(trial)
                if rmse < best_rmse:
                    best_rmse = rmse
                    best_local = trial[r]
                    improved = True
            coef_codes[r] = best_local
        if not improved:
            break
    return coef_codes, best_rmse


def gelu_coefficient_reoptimization():
    rows = []
    configs_to_test = [("Q4.4", 4, 4), ("Q4.6", 4, 6), ("Q4.8", 4, 8)]
    for name, int_bits, frac_w in configs_to_test:
        scale = 1 << frac_w
        codes = np.arange(-128, 128, dtype=np.int8)
        exact_ref = np.array([pa.gelu_exact(v / 16.0) for v in codes])

        # baseline (hardware's own coefficients, widened representation only)
        base_codes4 = [round(c * scale) for _, c in ps._ALPHA_REGIONS]
        base_bounds4 = [ub for ub, _ in ps._ALPHA_REGIONS]
        base_rmse = float(np.sqrt(np.mean((_gelu_eval_all_codes(int_bits, frac_w, base_bounds4, base_codes4) - exact_ref) ** 2)))

        opt4_codes, opt4_rmse = _optimize_alpha_coeffs(int_bits, frac_w, base_bounds4, base_codes4)

        bounds10 = list(np.linspace(0.4, 4.0, 10))
        init10 = [round(c * scale) for c in np.interp(bounds10, base_bounds4, [c for _, c in ps._ALPHA_REGIONS])]
        opt10_codes, opt10_rmse = _optimize_alpha_coeffs(int_bits, frac_w, bounds10, init10)

        rows.append({
            "config": name, "n_regions": 4, "variant": "hardware_coeffs_widened_repr", "rmse_vs_exact": base_rmse,
        })
        rows.append({
            "config": name, "n_regions": 4, "variant": "reoptimized", "rmse_vs_exact": opt4_rmse,
        })
        rows.append({
            "config": name, "n_regions": 10, "variant": "reoptimized", "rmse_vs_exact": opt10_rmse,
        })
    return rows


# =============================================================================
# ITEM 4b -- RMSNorm: is _RM_CONST_LN_SQRT_N a Q4.4-precision snapshot of the
# true constant, baked in regardless of frac_w?
# =============================================================================
_RM_CONST_TRUE = 0.5 * math.log(8)  # true value: 1.0397207708...
# ps._RM_CONST_LN_SQRT_N_Q44 = 17/16.0 = 1.0625 -- a Q4.4-rounded snapshot


def rmsnorm_with_const(x_i8, int_bits, frac_w, const_value):
    scale = 1 << frac_w
    n_anchors = max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)

    S = int(np.sum(x_i8.astype(np.int64) ** 2))
    shift_amt = 8 - frac_w
    s_shifted = (S << -shift_amt if shift_amt < 0 else S >> shift_amt) & 0xFFFFFFFFFFFFFFFF
    log_s = ps._tr_ln_eval(s_shifted, frac_w, int_bits + frac_w)
    reg_scalar_log = -(log_s >> 1)
    const_ln_sqrt_n = round(const_value * scale)
    ctrl_scalar = reg_scalar_log + const_ln_sqrt_n
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ctrl_scalar = max(lo, min(hi, ctrl_scalar))
    was_positive = ctrl_scalar > 0
    ctrl_guarded = -ctrl_scalar if was_positive else ctrl_scalar
    E = ps._tr_exp_eval(ctrl_guarded, frac_w, anchors, anchor_q_bits)
    if not was_positive:
        inv_rms = E
    else:
        E_safe = max(E, 1)
        inv_rms = round((scale * scale) / E_safe)
    inv_rms = max(0, min(hi, inv_rms))

    out = np.empty_like(x_i8)
    for i in range(8):
        product = int(x_i8[i]) * inv_rms
        y = product >> frac_w
        out[i] = np.clip(y, -128, 127).astype(np.int8)
    return out


def rmsnorm_const_precision_test(n_trials=2000, seed=6):
    rng = np.random.default_rng(seed)
    xs = [rng.integers(-127, 128, size=8, dtype=np.int8) for _ in range(n_trials)]
    rexact_all = np.array([pa.rmsnorm_exact(x.astype(np.float64) / 16.0) for x in xs])

    rows = []
    for name, int_bits, frac_w in ps.CONFIGS:
        r_baked = np.stack([rmsnorm_with_const(x, int_bits, frac_w, ps._RM_CONST_LN_SQRT_N_Q44) for x in xs]).astype(np.float64) / 16.0
        r_full = np.stack([rmsnorm_with_const(x, int_bits, frac_w, _RM_CONST_TRUE) for x in xs]).astype(np.float64) / 16.0
        rmse_baked = float(np.sqrt(np.mean((r_baked - rexact_all) ** 2)))
        rmse_full = float(np.sqrt(np.mean((r_full - rexact_all) ** 2)))
        rows.append({"config": name, "const_variant": "baked_17_16_Q4.4", "rmse_vs_exact": rmse_baked})
        rows.append({"config": name, "const_variant": "full_precision_0.5ln8", "rmse_vs_exact": rmse_full})
    return rows


# =============================================================================
# ITEM 5 -- RMSNorm large-scale failure: anchor horizon vs inv_rms resolution
# =============================================================================
def rmsnorm_precision_range_override(x_code, int_bits, frac_w, n_anchors_override=None):
    scale = 1 << frac_w
    if n_anchors_override is not None:
        n_anchors = n_anchors_override
    else:
        n_anchors = max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    io_lo, io_hi = -(1 << (int_bits + 3)), (1 << (int_bits + 3)) - 1

    S = int(np.sum(np.asarray(x_code, dtype=np.int64) ** 2))
    shift_amt = 8 - frac_w
    s_shifted = (S << -shift_amt if shift_amt < 0 else S >> shift_amt) & 0xFFFFFFFFFFFFFFFF
    log_s = ps._tr_ln_eval(s_shifted, frac_w, int_bits + frac_w)
    reg_scalar_log = -(log_s >> 1)
    const_ln_sqrt_n = round(ps._RM_CONST_LN_SQRT_N_Q44 * scale)
    ctrl_scalar = reg_scalar_log + const_ln_sqrt_n
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ctrl_scalar = max(lo, min(hi, ctrl_scalar))
    was_positive = ctrl_scalar > 0
    ctrl_guarded = -ctrl_scalar if was_positive else ctrl_scalar
    E = ps._tr_exp_eval(ctrl_guarded, frac_w, anchors, anchor_q_bits)
    if not was_positive:
        inv_rms = E
    else:
        E_safe = max(E, 1)
        inv_rms = round((scale * scale) / E_safe)
    inv_rms = max(0, min(hi, inv_rms))

    out = np.empty(len(x_code), dtype=np.int64)
    for i in range(len(x_code)):
        product = int(x_code[i]) * inv_rms
        y = product >> frac_w
        out[i] = max(io_lo, min(io_hi, y))
    return out


def rmsnorm_large_scale_test(n_vec=1500, vec_len=8, seed=7):
    real_vecs = pa.gen_distribution("gauss16", n_vec, vec_len, seed)
    variants = [
        ("Q8.4 (baseline, 15 anchors)", 8, 4, None),
        ("Q8.4, n_anchors=31", 8, 4, 31),
        ("Q8.4, n_anchors=63", 8, 4, 63),
        ("Q8.8 (baseline, 15 anchors)", 8, 8, None),
    ]
    mag_bins = [(0, 8), (8, 32), (32, 128), (128, 1e18)]
    rows = []
    for name, int_bits, frac_w, n_anch in variants:
        io_lo, io_hi = -(1 << (int_bits + 3)), (1 << (int_bits + 3)) - 1
        bin_acc = {b: [] for b in mag_bins}
        for row in real_vecs:
            rexact = pa.rmsnorm_exact(row)
            codes = np.clip(np.round(row * 16.0), io_lo, io_hi).astype(np.int64)
            r = rmsnorm_precision_range_override(codes, int_bits, frac_w, n_anch).astype(np.float64) / 16.0
            maxabs_vec = float(np.max(np.abs(row)))
            for lo_m, hi_m in mag_bins:
                if lo_m <= maxabs_vec < hi_m:
                    bin_acc[(lo_m, hi_m)].append(np.mean((r - rexact) ** 2))
                    break
        for (lo_m, hi_m), acc in bin_acc.items():
            if not acc:
                continue
            mse = float(np.mean(acc))
            rows.append({"variant": name, "mag_bin_lo": lo_m, "mag_bin_hi": hi_m if hi_m < 1e17 else "inf",
                         "n": len(acc), "rmse": math.sqrt(mse)})
    return rows


# =============================================================================
# ITEM 6 -- model vs RTL: LUT_IDX_W=3 (8 anchors) vs the model's default
# (15 anchors for wide configs)
# =============================================================================
def anchor_count_realism_check(n_vec=1500, vec_len=8, seed=8):
    configs = [("Q6.4", 6, 4), ("Q8.4", 8, 4), ("Q12.4", 12, 4)]
    distributions = ["uniform", "gauss4", "gauss16"]
    rows = []
    for dist in distributions:
        real_vecs = pa.gen_distribution(dist, n_vec, vec_len, seed)
        gexact_all = np.array([[pa.gelu_exact(v) for v in row] for row in real_vecs])
        rexact_all = np.array([pa.rmsnorm_exact(row) for row in real_vecs])
        for name, int_bits, frac_w in configs:
            io_lo, io_hi = -(1 << (int_bits + 3)), (1 << (int_bits + 3)) - 1
            for n_anchors, tag in [(8, "8_anchors_LUT_IDX_W3_real_RTL"), (15, "15_anchors_model_default")]:
                g_out, r_out = [], []
                for row in real_vecs:
                    codes = np.clip(np.round(row * 16.0), io_lo, io_hi).astype(np.int64)
                    anchor_q_bits = max(frac_w, 8)
                    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
                    # inline gelu/rmsnorm using the forced anchor table
                    g_row = []
                    for v in codes:
                        alpha = ps._alpha_stabilizer_eval(int(v), int_bits, frac_w)
                        one = 1 << frac_w
                        E = ps._tr_exp_eval(alpha, frac_w, anchors, anchor_q_bits)
                        pre_ln = E + one
                        ln_val = ps._tr_ln_eval(pre_ln, frac_w, int_bits + frac_w)
                        lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
                        neg_ln = max(lo, min(hi, -ln_val))
                        recip = ps._tr_exp_eval(neg_ln, frac_w, anchors, anchor_q_bits)
                        sigma = (one - recip) if v < 0 else recip
                        y = (int(v) * sigma) >> frac_w
                        g_row.append(max(io_lo, min(io_hi, y)) / 16.0)
                    g_out.append(g_row)
                    r_out.append(rmsnorm_precision_range_override(codes, int_bits, frac_w, n_anchors).astype(np.float64) / 16.0)
                g_out = np.array(g_out)
                r_out = np.array(r_out)
                g_rmse = float(np.sqrt(np.mean((g_out - gexact_all) ** 2)))
                r_rmse = float(np.sqrt(np.mean((r_out - rexact_all) ** 2)))
                rows.append({"config": name, "distribution": dist, "anchor_setting": tag,
                             "gelu_rmse_exact": g_rmse, "rmsnorm_rmse_exact": r_rmse})
    return rows


if __name__ == "__main__":
    print("=" * 78, "\nITEM 1 -- range test, unclipped exact reference\n", "=" * 78)
    r1 = range_sweep_unclipped_ref([("Q4.4", 4, 4), ("Q6.4", 6, 4), ("Q8.4", 8, 4), ("Q12.4", 12, 4)])
    write_csv(os.path.join(OUT_DIR, "range_sweep_unclipped_ref.csv"), r1,
              ["operator", "config", "distribution", "mag_bin_lo", "mag_bin_hi", "n", "mse", "rmse"])

    print("\n" + "=" * 78, "\nITEM 2 -- softmax headroom / sub_val2 clamp hypothesis\n", "=" * 78)
    r2 = softmax_headroom_test()
    print(r2)
    r2_rows = []
    for extra, d in r2["diff_vs_baseline_by_extra_bits"].items():
        r2_rows.append({"z_extra_int_bits": extra, **d})
    write_csv(os.path.join(OUT_DIR, "softmax_headroom.csv"), r2_rows,
              ["z_extra_int_bits", "n_vectors_differing", "frac_differing", "max_abs_lsb"])
    write_csv(os.path.join(OUT_DIR, "softmax_headroom_by_maxx.csv"), r2["err_by_max_x"],
              ["max_x_lo", "max_x_hi", "n", "mean_max_abs_lsb_vs_widened", "frac_differing"])

    print("\n" + "=" * 78, "\nITEM 3 -- grid sweep {4,5,6}x{4,5,6}\n", "=" * 78)
    r3 = grid_sweep()
    write_csv(os.path.join(OUT_DIR, "grid_sweep.csv"), r3,
              ["config", "int_bits", "frac_w", "width", "distribution",
               "gelu_rmse_exact", "rmsnorm_rmse_exact", "softmax_rmse_exact", "softmax_tvd_renorm_mean"])
    for r in r3:
        print(f"  {r['config']:<8} {r['distribution']:<14} gelu={r['gelu_rmse_exact']:.5f} "
              f"rms={r['rmsnorm_rmse_exact']:.5f} sm={r['softmax_rmse_exact']:.5f} smtvd={r['softmax_tvd_renorm_mean']:.5f}")

    print("\n" + "=" * 78, "\nITEM 4a -- GELU coefficient re-optimization\n", "=" * 78)
    r4a = gelu_coefficient_reoptimization()
    write_csv(os.path.join(OUT_DIR, "gelu_reoptimization.csv"), r4a, ["config", "n_regions", "variant", "rmse_vs_exact"])
    for r in r4a:
        print(f"  {r}")

    print("\n" + "=" * 78, "\nITEM 4b -- RMSNorm constant precision\n", "=" * 78)
    r4b = rmsnorm_const_precision_test()
    write_csv(os.path.join(OUT_DIR, "rmsnorm_const_precision.csv"), r4b, ["config", "const_variant", "rmse_vs_exact"])
    for r in r4b:
        print(f"  {r}")

    print("\n" + "=" * 78, "\nITEM 5 -- RMSNorm large-scale: anchor horizon vs inv_rms resolution\n", "=" * 78)
    r5 = rmsnorm_large_scale_test()
    write_csv(os.path.join(OUT_DIR, "rmsnorm_large_scale.csv"), r5, ["variant", "mag_bin_lo", "mag_bin_hi", "n", "rmse"])
    for r in r5:
        print(f"  {r}")

    print("\n" + "=" * 78, "\nITEM 6 -- 8 vs 15 anchors realism check\n", "=" * 78)
    r6 = anchor_count_realism_check()
    write_csv(os.path.join(OUT_DIR, "anchor_realism.csv"), r6,
              ["config", "distribution", "anchor_setting", "gelu_rmse_exact", "rmsnorm_rmse_exact"])
    for r in r6:
        print(f"  {r}")

    print("\nDone. CSVs in", OUT_DIR)
