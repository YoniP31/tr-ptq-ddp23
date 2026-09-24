#!/usr/bin/env python3
"""
tools/scripts/vpu_precision_archive/precision_analysis_v3.py -- third follow-up round:
fixes two model/reference issues (I/O LSB convention, and a reference that
isolates clipping from input rounding), re-baselines with re-optimized
constants, and re-runs the grid + targeted-widening experiments on top of
that corrected baseline. Python-only, no RTL touched.
"""
import csv as csvmod
import math
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.dirname(__file__))

import precision_sweep as ps  # noqa: E402
import precision_analysis as pa  # noqa: E402
import precision_analysis_v2 as v2  # noqa: E402

OUT_DIR = os.path.join(os.path.dirname(__file__), "out")
os.makedirs(OUT_DIR, exist_ok=True)


def write_csv(path, rows, fieldnames):
    with open(path, "w", newline="") as f:
        w = csvmod.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    print(f"wrote {path} ({len(rows)} rows)")


# =============================================================================
# ITEM 1 -- I/O LSB convention. ext_frac_w=4 ("legacy": fixed 1/16 external
# LSB regardless of config, matching the confirmed "downstream truncates to
# int8/Q4.4" SoC architecture) vs ext_frac_w=frac_w ("native": the config's
# own Qm.n port, LSB=2^-frac_w, as a real widened RTL port would have).
# =============================================================================
def alpha_stabilizer_eval_extfw(x_code, int_bits, frac_w, ext_frac_w, regions=None):
    regions = regions if regions is not None else ps._ALPHA_REGIONS
    x_real = x_code / float(1 << ext_frac_w)
    absx = abs(x_real)
    alpha = regions[-1][1]
    for ub, a in regions:
        if absx < ub:
            alpha = a
            break
    scale = 1 << frac_w
    x_wide = round(x_real * scale)
    alpha_code = round(alpha * scale) if isinstance(alpha, float) else alpha
    product = x_wide * alpha_code
    x_scaled = product >> frac_w
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    x_scaled = max(lo, min(hi, x_scaled))
    return -abs(x_scaled)


def gelu_precision_v3(x_code, int_bits, frac_w, ext_frac_w, regions=None, n_anchors_override=None, lut_idx_w=None, anchor_q_bits_override=None):
    scale = 1 << frac_w
    one = scale
    n_anchors = n_anchors_override if n_anchors_override is not None else max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = anchor_q_bits_override if anchor_q_bits_override is not None else max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1

    out = np.empty(len(x_code), dtype=np.int64)
    for idx in range(len(x_code)):
        x = int(x_code[idx])
        alpha = alpha_stabilizer_eval_extfw(x, int_bits, frac_w, ext_frac_w, regions)
        E = ps._tr_exp_eval(alpha, frac_w, anchors, anchor_q_bits, lut_idx_w)
        pre_ln = E + one
        ln_val = ps._tr_ln_eval(pre_ln, frac_w, int_bits + frac_w)
        neg_ln = max(-(1 << (int_bits + frac_w - 1)), min((1 << (int_bits + frac_w - 1)) - 1, -ln_val))
        recip = ps._tr_exp_eval(neg_ln, frac_w, anchors, anchor_q_bits, lut_idx_w)
        # x (ext_frac_w-scaled) * sigma (frac_w-scaled), >>frac_w cancels
        # ONLY sigma's own scale, leaving the result at x's native
        # ext_frac_w scale -- same pattern as RMSNorm's inv_rms multiply
        # below, and the one already validated bit-exact against real hw
        # at ext_frac_w==frac_w==4.
        sigma = (one - recip) if x < 0 else recip
        product = x * sigma
        y = product >> frac_w
        out[idx] = max(io_lo, min(io_hi, y))
    return out


def rmsnorm_precision_v3(x_code, int_bits, frac_w, ext_frac_w, const_value=None, n_anchors_override=None, lut_idx_w=None, w_mac_trunc_bits=None, anchor_q_bits_override=None, w_mac_saturate=False, acc_w=None):
    const_value = const_value if const_value is not None else ps._RM_CONST_LN_SQRT_N_Q44
    scale = 1 << frac_w
    n_anchors = n_anchors_override if n_anchors_override is not None else max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = anchor_q_bits_override if anchor_q_bits_override is not None else max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1

    # sum of squares: x is in ext_frac_w units, so x^2 is natively Q?.{2*ext_frac_w}
    S = int(np.sum(np.asarray(x_code, dtype=np.int64) ** 2))
    if acc_w is not None:  # mac_array_engine's signed ACC_W-bit accumulator wraps
        S = ((S + (1 << (acc_w - 1))) % (1 << acc_w)) - (1 << (acc_w - 1))
    shift_amt = 2 * ext_frac_w - frac_w
    sh_signed = S << -shift_amt if shift_amt < 0 else S >> shift_amt
    s_shifted = sh_signed & 0xFFFFFFFFFFFFFFFF
    if w_mac_trunc_bits is not None:
        # tr_nonlinear_vpu.sv's bb_mux_out assignment casts S>>>FRAC_W to
        # W_MAC bits (W_MAC'(...)) before it ever reaches the ln backbone --
        # W_MAC stays fixed at 16 regardless of W_VEC/FRAC_W, so for wide
        # enough FRAC_W (e.g. Q4.8) s_shifted can genuinely exceed 16 bits
        # and gets silently TRUNCATED (wrapped), not saturated. Confirmed by
        # direct RTL simulation: without this, the golden model disagreed
        # with tr_nonlinear_vpu RTL simulation on large-sum-of-squares
        # RMSNorm vectors. This is a real W_MAC-vs-W_VEC/FRAC_W architectural
        # limitation of the current design, not something this Python model
        # should silently "fix" -- it must replicate it to match real HW.
        if w_mac_saturate:
            mx = (1 << w_mac_trunc_bits) - 1  # rms_s_sat in tr_nonlinear_vpu.sv: signed compare, else low bits
            s_shifted = mx if sh_signed > mx else (sh_signed & mx)
        else:
            s_shifted = s_shifted & ((1 << w_mac_trunc_bits) - 1)
    log_s = ps._tr_ln_eval(s_shifted, frac_w, int_bits + frac_w)
    reg_scalar_log = -(log_s >> 1)
    const_ln_sqrt_n = round(const_value * scale)
    ctrl_scalar = reg_scalar_log + const_ln_sqrt_n
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ctrl_scalar = max(lo, min(hi, ctrl_scalar))
    was_positive = ctrl_scalar > 0
    ctrl_guarded = -ctrl_scalar if was_positive else ctrl_scalar
    E = ps._tr_exp_eval(ctrl_guarded, frac_w, anchors, anchor_q_bits, lut_idx_w)
    if not was_positive:
        inv_rms = E
    else:
        E_safe = max(E, 1)
        inv_rms = round((scale * scale) / E_safe)
    inv_rms = max(0, min(hi, inv_rms))

    out = np.empty(len(x_code), dtype=np.int64)
    for i in range(len(x_code)):
        # x (ext_frac_w units) * inv_rms (frac_w units) -> shift by frac_w
        # leaves the result in ext_frac_w units (matching x's own LSB).
        product = int(x_code[i]) * inv_rms
        y = product >> frac_w
        out[i] = max(io_lo, min(io_hi, y))
    return out


def softmax_precision_v3(x_code, int_bits, frac_w, ext_frac_w, n_anchors_override=None, lut_idx_w=None, anchor_q_bits_override=None):
    n_anchors = n_anchors_override if n_anchors_override is not None else max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = anchor_q_bits_override if anchor_q_bits_override is not None else max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    scale = 1 << frac_w
    io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1

    max_x = int(np.max(x_code))
    S = 0
    for i in range(8):
        d = max(io_lo, min(io_hi, int(x_code[i]) - max_x))
        d_wide = round(d * (scale / float(1 << ext_frac_w)))
        S += ps._tr_exp_eval_raw(d_wide, frac_w, anchors, anchor_q_bits, lut_idx_w)
    slice16 = (S >> anchor_q_bits) & 0xFFFFFFFFFFFFFFFF
    ln_S = ps._tr_ln_eval(max(slice16, 0), frac_w, int_bits + frac_w)
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ln_S = max(lo, min(hi, ln_S))
    max_x_wide = round(max_x * (scale / float(1 << ext_frac_w)))
    sub_val2 = max(lo, min(hi, max_x_wide + ln_S))

    out = np.empty(8, dtype=np.int64)
    for i in range(8):
        d2_wide = round(int(x_code[i]) * (scale / float(1 << ext_frac_w))) - sub_val2
        d2_wide = max(lo, min(hi, d2_wide))
        raw = ps._tr_exp_eval_raw(d2_wide, frac_w, anchors, anchor_q_bits, lut_idx_w)
        shifted = raw >> (anchor_q_bits + frac_w - 8)
        out[i] = max(0, min(255, shifted))
    return out


def io_lsb_mode_comparison(configs, n_vec=1500, vec_len=8, seed=9):
    distributions = ["uniform", "gauss4"]
    rows = []
    for dist in distributions:
        real_vecs = pa.gen_distribution(dist, n_vec, vec_len, seed)
        for name, int_bits, frac_w in configs:
            for mode_name, ext_frac_w in [("legacy_1_16", 4), ("native_2^-fracw", frac_w)]:
                io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1
                g_errs, r_errs = [], []
                for row in real_vecs:
                    codes = np.clip(np.round(row * (1 << ext_frac_w)), io_lo, io_hi).astype(np.int64)
                    real_q = codes.astype(np.float64) / (1 << ext_frac_w)  # quantized-not-clipped-vs-clipped handled by ref below
                    gexact = np.array([pa.gelu_exact(v) for v in real_q])
                    rexact = pa.rmsnorm_exact(real_q)
                    g = gelu_precision_v3(codes, int_bits, frac_w, ext_frac_w).astype(np.float64) / (1 << ext_frac_w)
                    r = rmsnorm_precision_v3(codes, int_bits, frac_w, ext_frac_w).astype(np.float64) / (1 << ext_frac_w)
                    g_errs.append(np.mean((g - gexact) ** 2))
                    r_errs.append(np.mean((r - rexact) ** 2))
                rows.append({
                    "config": name, "distribution": dist, "io_mode": mode_name, "ext_frac_w": ext_frac_w,
                    "gelu_rmse": math.sqrt(float(np.mean(g_errs))), "rmsnorm_rmse": math.sqrt(float(np.mean(r_errs))),
                })
    return rows


# =============================================================================
# ITEM 2 -- reference quantized to the config's own (ext_frac_w) LSB but NOT
# clipped, isolating clipping/saturation error from input-rounding noise.
# =============================================================================
def compute_refs(row, ext_frac_w):
    q = np.round(row * (1 << ext_frac_w)) / float(1 << ext_frac_w)  # quantized, NOT clipped
    gexact = np.array([pa.gelu_exact(v) for v in q])
    rexact = pa.rmsnorm_exact(q)
    sexact = pa.softmax_exact(q)
    return gexact, rexact, sexact


# =============================================================================
# ITEM 3 -- baseline with re-optimized alpha coeffs + full-precision RMSNorm
# constant for EVERY config (including Q4.4), plus Q4.4-with-original-
# hardware-constants reported separately.
# =============================================================================
_RM_CONST_TRUE = v2._RM_CONST_TRUE


def optimize_alpha_for_config(int_bits, frac_w, n_iters=4):
    base_bounds = [ub for ub, _ in ps._ALPHA_REGIONS]
    base_codes = [round(c * (1 << frac_w)) for _, c in ps._ALPHA_REGIONS]
    opt_codes, opt_rmse = v2._optimize_alpha_coeffs(int_bits, frac_w, base_bounds, base_codes, n_iters=n_iters)
    regions = list(zip(base_bounds, opt_codes))  # coefficients are now INTEGER CODES already at frac_w scale
    return regions, opt_rmse


def _regions_from_codes(bounds, codes):
    # alpha_stabilizer_eval_extfw expects (ub, coef) where coef is either a
    # float (gets re-quantized by *scale) or an already-quantized int code
    # (used as-is) -- codes here are already quantized at a SPECIFIC frac_w,
    # so they're only valid for that exact frac_w.
    return list(zip(bounds, codes))


GRID_CONFIGS = [
    ("Q4.4", 4, 4), ("Q4.6", 4, 6), ("Q5.5", 5, 5), ("Q5.4", 5, 4), ("Q6.6", 6, 6),
    ("Q4.8", 4, 8), ("Q5.7", 5, 7), ("Q8.4", 8, 4), ("Q8.8", 8, 8), ("Q12.4", 12, 4),
]


def build_grid_baselines():
    """Per-config: re-optimized alpha region codes + full-precision RMSNorm
    constant. Also returns Q4.4's ORIGINAL hardware alpha codes + baked
    constant, reported separately per item 3."""
    baselines = {}
    for name, int_bits, frac_w in GRID_CONFIGS:
        regions, rmse = optimize_alpha_for_config(int_bits, frac_w)
        baselines[name] = {"alpha_regions": regions, "const_value": _RM_CONST_TRUE, "gelu_opt_rmse_256codes": rmse}
    # Q4.4 with original hardware constants (widened-representation only, no
    # re-optimization, no full-precision constant) -- for side-by-side compare.
    orig_bounds = [ub for ub, _ in ps._ALPHA_REGIONS]
    orig_codes = [round(c * (1 << 4)) for _, c in ps._ALPHA_REGIONS]
    baselines["Q4.4_original_hw_constants"] = {
        "alpha_regions": list(zip(orig_bounds, orig_codes)), "const_value": ps._RM_CONST_LN_SQRT_N_Q44,
    }
    return baselines


# =============================================================================
# ITEM 4 -- grid, using item-3's re-optimized baseline, native I/O LSB (item
# 1's "as a real Qm.n port would have" mode -- see written answer for why),
# and item-2's quantized-not-clipped reference.
# =============================================================================
def grid_sweep_v3(baselines, n_vec=1500, vec_len=8, seed=10):
    distributions = ["uniform", "gauss4", "gauss16", "gauss_outlier"]
    rows = []
    for dist in distributions:
        real_vecs = pa.gen_distribution(dist, n_vec, vec_len, seed)
        for name, int_bits, frac_w in GRID_CONFIGS:
            ext_frac_w = frac_w  # native I/O LSB mode
            io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1
            regions = baselines[name]["alpha_regions"]
            const_value = baselines[name]["const_value"]

            g_errs, r_errs, s_errs, s_tvd = [], [], [], []
            for row in real_vecs:
                gexact, rexact, sexact = compute_refs(row, ext_frac_w)
                codes = np.clip(np.round(row * (1 << ext_frac_w)), io_lo, io_hi).astype(np.int64)
                g = gelu_precision_v3(codes, int_bits, frac_w, ext_frac_w, regions=regions).astype(np.float64) / (1 << ext_frac_w)
                r = rmsnorm_precision_v3(codes, int_bits, frac_w, ext_frac_w, const_value=const_value).astype(np.float64) / (1 << ext_frac_w)
                s = softmax_precision_v3(codes, int_bits, frac_w, ext_frac_w).astype(np.float64) / 255.0
                g_errs.append(np.mean((g - gexact) ** 2))
                r_errs.append(np.mean((r - rexact) ** 2))
                s_errs.append(np.mean((s - sexact) ** 2))
                s_renorm = s / max(s.sum(), 1e-12)
                s_tvd.append(pa.tvd(s_renorm, sexact))

            rows.append({
                "config": name, "int_bits": int_bits, "frac_w": frac_w, "width": int_bits + frac_w,
                "distribution": dist,
                "gelu_rmse": math.sqrt(float(np.mean(g_errs))),
                "rmsnorm_rmse": math.sqrt(float(np.mean(r_errs))),
                "softmax_rmse": math.sqrt(float(np.mean(s_errs))),
                "softmax_tvd_renorm": float(np.mean(s_tvd)),
            })
    return rows


# =============================================================================
# ITEM 5 -- targeted widening: softmax sub_val2 +1 int bit, RMSNorm inv_rms
# +4 frac bits, both at Q4.4 (legacy I/O, original hw constants -- isolating
# JUST the one targeted register), compared against full Q5.5 on uniform.
# =============================================================================
def rmsnorm_inv_rms_widened(x_i8, extra_frac_bits):
    """Q4.4 EVERYWHERE (ctrl_scalar/S/ln stay at frac_w=4, ORIGINAL baked
    constant) except the exp()/reciprocal step used to form inv_rms, which
    gets extra_frac_bits of additional fractional resolution -- zero-padding
    ctrl_guarded up to the wider frac_w before the exp call, exactly like
    tr_gelu.sv's own Q4.4->Q4.8 zero-pad trick before its ln ALU call."""
    int_bits, frac_w = 4, 4
    n_anchors, anchor_q_bits = 8, 8
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    scale = 1 << frac_w

    S = int(np.sum(x_i8.astype(np.int64) ** 2))
    s_shifted = (S >> 4) & 0xFFFFFFFFFFFFFFFF
    log_s = ps._tr_ln_eval(s_shifted, frac_w, int_bits + frac_w)
    reg_scalar_log = -(log_s >> 1)
    const_ln_sqrt_n = round(ps._RM_CONST_LN_SQRT_N_Q44 * scale)
    ctrl_scalar = reg_scalar_log + const_ln_sqrt_n
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ctrl_scalar = max(lo, min(hi, ctrl_scalar))
    was_positive = ctrl_scalar > 0
    ctrl_guarded = -ctrl_scalar if was_positive else ctrl_scalar

    frac_w_inv = frac_w + extra_frac_bits
    anchor_q_bits_inv = max(frac_w_inv, 8)
    anchors_inv = ps._exp_anchor_table(n_anchors, anchor_q_bits_inv)
    ctrl_guarded_wide = ctrl_guarded << extra_frac_bits
    E_wide = ps._tr_exp_eval(ctrl_guarded_wide, frac_w_inv, anchors_inv, anchor_q_bits_inv)
    scale_inv = 1 << frac_w_inv
    if not was_positive:
        inv_rms_wide = E_wide
    else:
        E_safe = max(E_wide, 1)
        inv_rms_wide = round((scale_inv * scale_inv) / E_safe)
    hi_inv = (1 << (int_bits + frac_w_inv - 1)) - 1
    inv_rms_wide = max(0, min(hi_inv, inv_rms_wide))

    out = np.empty_like(x_i8)
    for i in range(8):
        product = int(x_i8[i]) * inv_rms_wide
        y = product >> frac_w_inv
        out[i] = np.clip(y, -128, 127).astype(np.int8)
    return out


def targeted_widening_test(n_trials=2000, seed=11):
    rng = np.random.default_rng(seed)
    xs = [rng.integers(-127, 128, size=8, dtype=np.int8) for _ in range(n_trials)]
    real_vecs = [x.astype(np.float64) / 16.0 for x in xs]

    sexact_all = np.array([pa.softmax_exact(rv) for rv in real_vecs])
    rexact_all = np.array([pa.rmsnorm_exact(rv) for rv in real_vecs])

    # softmax: baseline Q4.4, sub_val2+1int-bit, full Q5.5 (native I/O, orig hw regions n/a for softmax)
    sm_base = np.stack([ps.softmax_precision(x, 4, 4) for x in xs]).astype(np.float64) / 255.0
    sm_zwiden = np.stack([v2.softmax_z_widened(x, 1)[0] for x in xs]).astype(np.float64) / 255.0
    io55 = -(1 << (5 + 5 - 1)), (1 << (5 + 5 - 1)) - 1
    sm_55 = []
    for rv in real_vecs:
        codes = np.clip(np.round(rv * (1 << 5)), *io55).astype(np.int64)
        sm_55.append(softmax_precision_v3(codes, 5, 5, 5).astype(np.float64) / 255.0)
    sm_55 = np.array(sm_55)

    def sm_stats(out):
        rmse = float(np.sqrt(np.mean((out - sexact_all) ** 2)))
        tvd_list = [pa.tvd(out[i] / max(out[i].sum(), 1e-12), sexact_all[i]) for i in range(len(out))]
        return rmse, float(np.mean(tvd_list))

    sm_rows = []
    for label, out in [("Q4.4 baseline", sm_base), ("Q4.4 + sub_val2 +1 int bit", sm_zwiden), ("Q5.5 (full)", sm_55)]:
        rmse, tvd_m = sm_stats(out)
        sm_rows.append({"variant": label, "rmse": rmse, "tvd_renorm_mean": tvd_m})

    # rmsnorm: baseline Q4.4, inv_rms+4frac-bits, full Q5.5
    rm_base = np.stack([ps.rmsnorm_precision(x, 4, 4) for x in xs]).astype(np.float64) / 16.0
    rm_widen = np.stack([rmsnorm_inv_rms_widened(x, 4) for x in xs]).astype(np.float64) / 16.0
    rm_55 = []
    for rv in real_vecs:
        codes = np.clip(np.round(rv * (1 << 5)), *io55).astype(np.int64)
        rm_55.append(rmsnorm_precision_v3(codes, 5, 5, 5, const_value=_RM_CONST_TRUE).astype(np.float64) / (1 << 5))
    rm_55 = np.array(rm_55)

    rm_rows = []
    for label, out in [("Q4.4 baseline", rm_base), ("Q4.4 + inv_rms +4 frac bits", rm_widen), ("Q5.5 (full)", rm_55)]:
        rmse = float(np.sqrt(np.mean((out - rexact_all) ** 2)))
        rm_rows.append({"variant": label, "rmse": rmse})

    return sm_rows, rm_rows


if __name__ == "__main__":
    print("=" * 78, "\nITEM 1 -- I/O LSB convention comparison\n", "=" * 78)
    r1 = io_lsb_mode_comparison([("Q4.4", 4, 4), ("Q5.5", 5, 5), ("Q6.6", 6, 6), ("Q8.4", 8, 4), ("Q8.8", 8, 8)])
    write_csv(os.path.join(OUT_DIR, "io_lsb_mode_comparison.csv"), r1,
              ["config", "distribution", "io_mode", "ext_frac_w", "gelu_rmse", "rmsnorm_rmse"])
    for r in r1:
        print(f"  {r['config']:<6} {r['distribution']:<8} {r['io_mode']:<16} gelu={r['gelu_rmse']:.5f} rms={r['rmsnorm_rmse']:.5f}")

    print("\n" + "=" * 78, "\nITEM 3 -- building re-optimized baselines per grid config\n", "=" * 78)
    baselines = build_grid_baselines()
    for name, info in baselines.items():
        print(f"  {name}: const={info['const_value']:.6f} regions={info['alpha_regions']}")

    print("\n" + "=" * 78, "\nITEM 4 -- grid sweep (10 configs x 4 distributions)\n", "=" * 78)
    r4 = grid_sweep_v3(baselines)
    write_csv(os.path.join(OUT_DIR, "grid_sweep_v3.csv"), r4,
              ["config", "int_bits", "frac_w", "width", "distribution",
               "gelu_rmse", "rmsnorm_rmse", "softmax_rmse", "softmax_tvd_renorm"])
    for r in r4:
        print(f"  {r['config']:<6} {r['distribution']:<14} gelu={r['gelu_rmse']:.5f} rms={r['rmsnorm_rmse']:.5f} "
              f"sm_rmse={r['softmax_rmse']:.5f} sm_tvd={r['softmax_tvd_renorm']:.5f}")

    print("\n" + "=" * 78, "\nITEM 5 -- targeted widening vs Q5.5\n", "=" * 78)
    sm_rows, rm_rows = targeted_widening_test()
    write_csv(os.path.join(OUT_DIR, "targeted_widening_softmax.csv"), sm_rows, ["variant", "rmse", "tvd_renorm_mean"])
    write_csv(os.path.join(OUT_DIR, "targeted_widening_rmsnorm.csv"), rm_rows, ["variant", "rmse"])
    for r in sm_rows:
        print(f"  softmax {r}")
    for r in rm_rows:
        print(f"  rmsnorm {r}")

    print("\nDone. CSVs in", OUT_DIR)
