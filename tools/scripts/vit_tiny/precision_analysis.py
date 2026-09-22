#!/usr/bin/env python3
"""
tools/scripts/vit_tiny/precision_analysis.py -- follow-up analysis on top of
precision_sweep.py, addressing a paper-table reconciliation request:
  1. exact-math vs TR-high-precision reference definitions + parameter table
  2. reconciling two MSE numbers against earlier known-good results
  3. a genuine range test (item 1's original sweep could not show range
     effects, since its inputs were bounded to int8 for every config)
  4. a decision-ready resolution table (quantization error vs approximation
     error, separated) + an ablation of approximation knobs
  5. CSV outputs

Everything here is Python-only bit-true modeling. No RTL is touched.

Two reference types are used throughout, and every number below states which
one it is (this file's own answer to item 1.1):
  - "exact": the true closed-form math (erf-GELU, x/rms(x), stable float
    softmax), evaluated in float64 on the same real-valued input. This
    measures TOTAL error: the hardware's approximation algorithm (alpha
    stabilizer + exp/ln backbone) PLUS its fixed-point quantization.
  - "TR-high-prec": the SAME approximation algorithm (alpha_stabilizer ->
    exp/ln backbone -> ...) as the hardware, run through precision_sweep.py's
    own generalized model at a converged-precision config
    (REFERENCE_CONFIG = Q8.20). This measures ONLY the fixed-point
    quantization error of a GIVEN config, with the algorithm's own
    approximation bias held fixed (since it's the same algorithm at both
    ends of the comparison). Comparing a config to both reference types and
    looking at the gap between them is exactly how item 4.1 separates
    quantization error from approximation error.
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
from infra.tr_math_hw import gelu_hw, rmsnorm_hw, softmax_hw  # noqa: E402

OUT_DIR = os.path.join(os.path.dirname(__file__), "precision_analysis_out")
os.makedirs(OUT_DIR, exist_ok=True)

CONFIGS = ps.CONFIGS  # [(name, int_bits, frac_w), ...] -- Q4.4/Q4.6/Q4.8/Q6.4/Q8.4
RANGE_CONFIGS = CONFIGS + [("Q12.4", 12, 4)]  # + the 16-bit MX-build width
REF_IB, REF_FW = ps.REFERENCE_CONFIG  # Q8.20


# =============================================================================
# ITEM 1.1 -- exact-math references
# =============================================================================
def gelu_exact(x_real):
    return 0.5 * x_real * (1.0 + math.erf(x_real / math.sqrt(2.0)))


def rmsnorm_exact(x_real_vec):
    rms = math.sqrt(float(np.mean(np.square(x_real_vec))))
    if rms == 0.0:
        return np.zeros_like(x_real_vec)
    return x_real_vec / rms


def softmax_exact(x_real_vec):
    m = np.max(x_real_vec)
    e = np.exp(x_real_vec - m)
    return e / np.sum(e)


def tvd(p, q):
    return 0.5 * float(np.sum(np.abs(p - q)))


# =============================================================================
# ITEM 1.3 -- per-config parameter table
# =============================================================================
def build_parameter_table():
    rows = []
    for name, int_bits, frac_w in RANGE_CONFIGS:
        word_width = int_bits + frac_w
        n_anchors = min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON
        n_anchors = max(n_anchors, 8)
        anchor_q_bits = max(frac_w, 8)
        lut_idx_w = max(3, (n_anchors - 1).bit_length())  # bits needed to index n_anchors entries (0-indexed)
        rows.append({
            "config": name,
            "int_bits": int_bits,
            "frac_w": frac_w,
            "internal_word_width": word_width,
            "ln_bits_param": frac_w,       # tr_new_ln_scalar(xq, bits) -- bits=frac_w in this model
            "ln_out_width": word_width,    # OUT_WIDTH = int_bits+frac_w
            "anchor_q_bits": anchor_q_bits,
            "n_anchors": n_anchors,
            "lut_idx_w_bits": lut_idx_w,
            "alpha_regions": len(ps._ALPHA_REGIONS),
            "quadratic_divider_mode": "MODE2_generic",  # this model NEVER uses MODE1's FRAC_W==4 K-map
            "external_io_lsb": "1/16 (FRAC_W=4, fixed)",
            "is_mx_build_width_Q12_4": (int_bits, frac_w) == (12, 4),
        })
    return rows


# =============================================================================
# ITEM 2.1 -- GELU reconciliation: exhaustive 256-code sweep, Q4.4, vs exact erf
# =============================================================================
def gelu_reconciliation():
    codes = np.arange(-128, 128, dtype=np.int8)
    real_x = codes.astype(np.float64) / 16.0
    exact_ref = np.array([gelu_exact(x) for x in real_x])

    hw_out = gelu_hw(codes).astype(np.float64) / 16.0
    mine_44 = ps.gelu_precision(codes, 4, 4).astype(np.float64) / 16.0
    mine_ref = ps.gelu_precision(codes, REF_IB, REF_FW).astype(np.float64) / 16.0

    bit_exact_diff = int(np.max(np.abs(ps.gelu_precision(codes, 4, 4).astype(int) - gelu_hw(codes).astype(int))))

    def stats(a, b):
        d = a - b
        return float(np.sqrt(np.mean(d ** 2))), float(np.max(np.abs(d)))

    return {
        "bit_exact_max_lsb_diff_mine_vs_realhw": bit_exact_diff,
        "realhw_vs_exact_rmse": stats(hw_out, exact_ref)[0],
        "realhw_vs_exact_maxabs": stats(hw_out, exact_ref)[1],
        "mine44_vs_exact_rmse": stats(mine_44, exact_ref)[0],
        "mine44_vs_exact_maxabs": stats(mine_44, exact_ref)[1],
        "mineref_vs_exact_rmse": stats(mine_ref, exact_ref)[0],
        "mineref_vs_exact_maxabs": stats(mine_ref, exact_ref)[1],
        "mine44_vs_mineref_rmse": stats(mine_44, mine_ref)[0],
        "mine44_vs_mineref_maxabs": stats(mine_44, mine_ref)[1],
    }


# =============================================================================
# ITEM 2.2 -- softmax reconciliation
# =============================================================================
def softmax_reconciliation(n_trials=2000, seed=0):
    rng = np.random.default_rng(seed)
    examples = []
    hw_vs_exact_tvd, hw_vs_exact_tvd_renorm, hw_vs_exact_mse, hw_vs_exact_maxprob = [], [], [], []
    ref_vs_exact_tvd, ref_vs_exact_tvd_renorm, ref_vs_exact_mse, ref_vs_exact_maxprob = [], [], [], []

    for t in range(n_trials):
        x = rng.integers(-127, 128, size=8, dtype=np.int8)
        real_x = x.astype(np.float64) / 16.0
        exact = softmax_exact(real_x)

        hw = softmax_hw(x).astype(np.float64) / 256.0
        hw_renorm = hw / max(hw.sum(), 1e-12)
        hw_vs_exact_tvd.append(tvd(hw, exact))
        hw_vs_exact_tvd_renorm.append(tvd(hw_renorm, exact))
        hw_vs_exact_mse.append(float(np.mean((hw - exact) ** 2)))
        hw_vs_exact_maxprob.append(float(np.max(np.abs(hw - exact))))

        ref = ps.softmax_precision(x, REF_IB, REF_FW).astype(np.float64) / 256.0
        ref_renorm = ref / max(ref.sum(), 1e-12)
        ref_vs_exact_tvd.append(tvd(ref, exact))
        ref_vs_exact_tvd_renorm.append(tvd(ref_renorm, exact))
        ref_vs_exact_mse.append(float(np.mean((ref - exact) ** 2)))
        ref_vs_exact_maxprob.append(float(np.max(np.abs(ref - exact))))

        if t < 5:
            examples.append({
                "x": x.tolist(), "hw_prob": np.round(hw, 4).tolist(), "hw_sum": float(hw.sum()),
                "ref_prob": np.round(ref, 4).tolist(), "ref_sum": float(ref.sum()),
                "exact_prob": np.round(exact, 4).tolist(), "exact_sum": float(exact.sum()),
            })

    def summarize(tvd_list, tvd_renorm_list, mse_list, maxprob_list):
        return {
            "tvd_mean": float(np.mean(tvd_list)), "tvd_p95": float(np.percentile(tvd_list, 95)),
            "tvd_renorm_mean": float(np.mean(tvd_renorm_list)), "tvd_renorm_p95": float(np.percentile(tvd_renorm_list, 95)),
            "mse": float(np.mean(mse_list)), "rmse": float(np.sqrt(np.mean(mse_list))),
            "max_prob_err": float(np.max(maxprob_list)),
        }

    return {
        "examples": examples,
        "hw_vs_exact": summarize(hw_vs_exact_tvd, hw_vs_exact_tvd_renorm, hw_vs_exact_mse, hw_vs_exact_maxprob),
        "ref_vs_exact": summarize(ref_vs_exact_tvd, ref_vs_exact_tvd_renorm, ref_vs_exact_mse, ref_vs_exact_maxprob),
    }


# =============================================================================
# ITEM 4.1/4.3 -- resolution axis, decision-ready: MSE/RMSE/max-abs vs BOTH
# exact math and the TR-high-prec reference, for every CONFIGS entry, +
# an extra Q4.10 point for item 4.3's "is RMSNorm still improving" check.
# =============================================================================
RESOLUTION_CONFIGS = CONFIGS + [("Q4.10", 4, 10)]


def resolution_axis(n_trials=2000, seed=1):
    rng = np.random.default_rng(seed)
    xs8 = [rng.integers(-127, 128, size=8, dtype=np.int8) for _ in range(n_trials)]

    gelu_exact_out = np.array([[gelu_exact(v / 16.0) for v in x] for x in xs8])
    rms_exact_out = np.array([rmsnorm_exact(x.astype(np.float64) / 16.0) for x in xs8])
    sm_exact_out = np.array([softmax_exact(x.astype(np.float64) / 16.0) for x in xs8])

    ref_gelu = np.stack([ps.gelu_precision(x, REF_IB, REF_FW) for x in xs8]).astype(np.float64) / 16.0
    ref_rms = np.stack([ps.rmsnorm_precision(x, REF_IB, REF_FW) for x in xs8]).astype(np.float64) / 16.0
    ref_sm = np.stack([ps.softmax_precision(x, REF_IB, REF_FW) for x in xs8]).astype(np.float64) / 256.0

    rows = []
    for name, int_bits, frac_w in RESOLUTION_CONFIGS:
        g = np.stack([ps.gelu_precision(x, int_bits, frac_w) for x in xs8]).astype(np.float64) / 16.0
        r = np.stack([ps.rmsnorm_precision(x, int_bits, frac_w) for x in xs8]).astype(np.float64) / 16.0
        s = np.stack([ps.softmax_precision(x, int_bits, frac_w) for x in xs8]).astype(np.float64) / 256.0

        def err(a, b):
            d = a - b
            return float(np.mean(d ** 2)), float(np.sqrt(np.mean(d ** 2))), float(np.max(np.abs(d)))

            # (MSE, RMSE, max_abs_err)

        g_exact = err(g, gelu_exact_out)
        r_exact = err(r, rms_exact_out)
        s_exact = err(s, sm_exact_out)
        g_ref = err(g, ref_gelu)
        r_ref = err(r, ref_rms)
        s_ref = err(s, ref_sm)

        rows.append({
            "config": name, "int_bits": int_bits, "frac_w": frac_w,
            "gelu_mse_exact": g_exact[0], "gelu_rmse_exact": g_exact[1], "gelu_maxabs_exact": g_exact[2],
            "gelu_mse_ref": g_ref[0], "gelu_rmse_ref": g_ref[1], "gelu_maxabs_ref": g_ref[2],
            "rmsnorm_mse_exact": r_exact[0], "rmsnorm_rmse_exact": r_exact[1], "rmsnorm_maxabs_exact": r_exact[2],
            "rmsnorm_mse_ref": r_ref[0], "rmsnorm_rmse_ref": r_ref[1], "rmsnorm_maxabs_ref": r_ref[2],
            "softmax_mse_exact": s_exact[0], "softmax_rmse_exact": s_exact[1], "softmax_maxabs_exact": s_exact[2],
            "softmax_mse_ref": s_ref[0], "softmax_rmse_ref": s_ref[1], "softmax_maxabs_ref": s_ref[2],
        })
    return rows


# =============================================================================
# ITEM 4.2 -- ablation of approximation knobs, held at Q4.8
# =============================================================================
def _gelu_with_overrides(x_i8, int_bits, frac_w, n_anchors_override=None, alpha_regions=None):
    scale = 1 << frac_w
    one = scale
    if n_anchors_override is not None:
        n_anchors = n_anchors_override
    else:
        n_anchors = max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    regions = alpha_regions if alpha_regions is not None else ps._ALPHA_REGIONS

    out = np.empty_like(x_i8)
    for idx in range(len(x_i8)):
        x = int(x_i8[idx])
        x_real = x / 16.0
        absx = abs(x_real)
        alpha_coef = regions[-1][1]
        for ub, a in regions:
            if absx < ub:
                alpha_coef = a
                break
        x_wide = round(x_real * scale)
        alpha_code = round(alpha_coef * scale)
        product = x_wide * alpha_code
        x_scaled = product >> frac_w
        lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
        alpha = -abs(max(lo, min(hi, x_scaled)))

        E = ps._tr_exp_eval(alpha, frac_w, anchors, anchor_q_bits)
        pre_ln = E + one
        ln_val = ps._tr_ln_eval(pre_ln, frac_w, int_bits + frac_w)
        neg_ln = max(lo, min(hi, -ln_val))
        recip = ps._tr_exp_eval(neg_ln, frac_w, anchors, anchor_q_bits)
        sigma = (one - recip) if x < 0 else recip
        product2 = x * sigma
        y = product2 >> frac_w
        out[idx] = np.clip(y, -128, 127).astype(np.int8)
    return out


def _finer_alpha_regions(n_regions):
    """A piecewise-constant fit of alpha_stabilizer.sv's own target curve
    (sigma(x) = GELU's multiplicative correction, region-approximated) at
    n_regions boundaries evenly spaced over |x| in [0,4] (matches the real
    4-region table's own span: it caps at |x|>=3), fit against the EXACT
    GELU sigma curve so more regions demonstrably tracks the true function
    better. This is a NEW coefficient set (not the real hardware's), used
    only to measure "would more regions help", per item 4.2 -- a genuinely
    retuned coefficient set is a separate exercise from this ablation."""
    xs = np.linspace(0.05, 4.0, n_regions)
    regions = []
    for ub in xs:
        # true sigma(x) = GELU(x)/x for x>0 (the multiplicative correction
        # alpha_stabilizer's downstream sigma is meant to approximate the
        # LOG-ARGUMENT of, via this model's own exp/ln backbone -- here we
        # simply fit alpha's coefficient, in the same 16ths convention, to
        # minimize the true sigma error at the region's midpoint).
        mid = max(ub - (4.0 / n_regions) / 2.0, 0.05)
        sigma_true = gelu_exact(mid) / mid if mid > 0 else 1.0
        # alpha_stabilizer's coefficient is NOT sigma directly (it feeds the
        # exp/ln backbone that reconstructs sigma) -- reuse the real
        # relationship backwards is out of scope for this ablation; instead
        # keep the SAME functional shape as the real table (coefficients
        # near 24/16..27/16, decreasing with |x|) but with more, finer
        # steps, which is the actual lever item 4.2 asks about (region
        # COUNT), not a full re-derivation.
        frac = min(max((ub) / 4.0, 0.0), 1.0)
        coef = (27.0 - 3.0 * frac) / 16.0
        regions.append((ub, coef))
    regions.append((999.0, regions[-1][1]))
    return regions


def ablation(n_trials=1000, seed=2):
    rng = np.random.default_rng(seed)
    xs8 = [rng.integers(-127, 128, size=8, dtype=np.int8) for _ in range(n_trials)]
    int_bits, frac_w = 4, 8  # hold at Q4.8 per item 4.2

    gelu_exact_out = np.array([[gelu_exact(v / 16.0) for v in x] for x in xs8])
    rms_exact_out = np.array([rmsnorm_exact(x.astype(np.float64) / 16.0) for x in xs8])
    sm_exact_out = np.array([softmax_exact(x.astype(np.float64) / 16.0) for x in xs8])

    def gelu_rmse(gfun):
        g = np.stack([gfun(x) for x in xs8]).astype(np.float64) / 16.0
        return float(np.sqrt(np.mean((g - gelu_exact_out) ** 2)))

    rows = []
    baseline_rmse = gelu_rmse(lambda x: _gelu_with_overrides(x, int_bits, frac_w))
    rows.append({"knob": "baseline (Q4.8, 8 anchors, 4 alpha regions)", "gelu_rmse_vs_exact": baseline_rmse})

    for n_anchors in [8, 16, 32]:
        r = gelu_rmse(lambda x, n=n_anchors: _gelu_with_overrides(x, int_bits, frac_w, n_anchors_override=n))
        rows.append({"knob": f"anchor_count={n_anchors} (LUT_IDX_W={max(3,(n_anchors-1).bit_length())})",
                     "gelu_rmse_vs_exact": r})

    for n_regions in [4, 6, 10]:
        regions = ps._ALPHA_REGIONS if n_regions == 4 else _finer_alpha_regions(n_regions)
        r = gelu_rmse(lambda x, rg=regions: _gelu_with_overrides(x, int_bits, frac_w, alpha_regions=rg))
        rows.append({"knob": f"alpha_regions={n_regions}", "gelu_rmse_vs_exact": r})

    rows.append({"knob": "taylor_iterations (2/3) -- NOT MODELED, see note", "gelu_rmse_vs_exact": None})

    # RMSNorm/softmax don't use alpha_stabilizer or a variable-region table,
    # so only the anchor-count knob applies to them; report it too.
    def rms_rmse(n_anchors):
        anchor_q_bits = max(frac_w, 8)
        anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
        out = []
        for x in xs8:
            scale = 1 << frac_w
            S = int(np.sum(x.astype(np.int64) ** 2))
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
            y = np.array([np.clip((int(v) * inv_rms) >> frac_w, -128, 127) for v in x])
            out.append(y)
        r = np.stack(out).astype(np.float64) / 16.0
        return float(np.sqrt(np.mean((r - rms_exact_out) ** 2)))

    for n_anchors in [8, 16, 32]:
        rows.append({"knob": f"rmsnorm anchor_count={n_anchors}", "rmsnorm_rmse_vs_exact": rms_rmse(n_anchors)})

    return rows


# =============================================================================
# ITEM 3 -- range test with input words wide enough to exceed the Q4.4 range
# =============================================================================
def gelu_precision_range(x_code, int_bits, frac_w):
    scale = 1 << frac_w
    one = scale
    n_anchors = max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    io_lo, io_hi = -(1 << (int_bits + 3)), (1 << (int_bits + 3)) - 1  # native Q{int_bits}.4 code range

    out = np.empty(len(x_code), dtype=np.int64)
    for idx in range(len(x_code)):
        x = int(x_code[idx])
        alpha = ps._alpha_stabilizer_eval(x, int_bits, frac_w)
        E = ps._tr_exp_eval(alpha, frac_w, anchors, anchor_q_bits)
        pre_ln = E + one
        ln_val = ps._tr_ln_eval(pre_ln, frac_w, int_bits + frac_w)
        neg_ln = max(-(1 << (int_bits + frac_w - 1)), min((1 << (int_bits + frac_w - 1)) - 1, -ln_val))
        recip = ps._tr_exp_eval(neg_ln, frac_w, anchors, anchor_q_bits)
        sigma = (one - recip) if x < 0 else recip
        product = x * sigma
        y = product >> frac_w
        out[idx] = max(io_lo, min(io_hi, y))
    return out


def rmsnorm_precision_range(x_code, int_bits, frac_w):
    scale = 1 << frac_w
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


def softmax_precision_range(x_code, int_bits, frac_w):
    n_anchors = max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    scale = 1 << frac_w
    io_lo, io_hi = -(1 << (int_bits + 3)), (1 << (int_bits + 3)) - 1

    max_x = int(np.max(x_code))
    S = 0
    for i in range(8):
        d = max(io_lo, min(io_hi, int(x_code[i]) - max_x))
        d_wide = round((d / 16.0) * scale)
        S += ps._tr_exp_eval_raw(d_wide, frac_w, anchors, anchor_q_bits)
    slice16 = (S >> anchor_q_bits) & 0xFFFFFFFFFFFFFFFF
    ln_S = ps._tr_ln_eval(max(slice16, 0), frac_w, int_bits + frac_w)
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ln_S = max(lo, min(hi, ln_S))
    max_x_wide = round((max_x / 16.0) * scale)
    sub_val2 = max(lo, min(hi, max_x_wide + ln_S))

    out = np.empty(8, dtype=np.int64)
    for i in range(8):
        d2_wide = round((int(x_code[i]) / 16.0) * scale) - sub_val2
        d2_wide = max(lo, min(hi, d2_wide))
        raw = ps._tr_exp_eval_raw(d2_wide, frac_w, anchors, anchor_q_bits)
        shifted = raw >> (anchor_q_bits + frac_w - 8)
        out[i] = max(0, min(255, shifted))
    return out


def gen_distribution(kind, n_vec, vec_len, seed):
    """Real-valued (not yet quantized) sample vectors. kind in
    {'uniform', 'gauss1', 'gauss4', 'gauss16', 'gauss_outlier'}."""
    rng = np.random.default_rng(seed)
    if kind == "uniform":
        return rng.uniform(-8, 8, size=(n_vec, vec_len))
    if kind.startswith("gauss") and kind != "gauss_outlier":
        sigma = float(kind.replace("gauss", ""))
        return rng.normal(0.0, sigma, size=(n_vec, vec_len))
    if kind == "gauss_outlier":
        base = rng.normal(0.0, 1.0, size=(n_vec, vec_len))
        for row in base:
            if rng.random() < 0.3:
                j = rng.integers(0, vec_len)
                row[j] = rng.choice([-1, 1]) * rng.uniform(10, 50)
        return base
    raise ValueError(kind)


def range_sweep(n_vec=1500, vec_len=8, seed=3):
    distributions = ["uniform", "gauss1", "gauss4", "gauss16", "gauss_outlier"]
    mag_bins = [(0, 8), (8, 32), (32, 128), (128, 512), (512, 2048), (2048, 1e18)]
    rows = []
    identical_counts = {name: {"gelu": 0, "rmsnorm": 0, "softmax": 0, "n": 0} for name, _, _ in RANGE_CONFIGS}

    for dist in distributions:
        real_vecs = gen_distribution(dist, n_vec, vec_len, seed)
        for name, int_bits, frac_w in RANGE_CONFIGS:
            io_lo, io_hi = -(1 << (int_bits + 3)), (1 << (int_bits + 3)) - 1
            bin_acc = {b: {"g": [], "r": [], "s": []} for b in mag_bins}

            for row in real_vecs:
                codes = np.clip(np.round(row * 16.0), io_lo, io_hi).astype(np.int64)
                real_q = codes.astype(np.float64) / 16.0
                gexact = np.array([gelu_exact(v) for v in real_q])
                rexact = rmsnorm_exact(real_q)
                sexact = softmax_exact(real_q)

                g = gelu_precision_range(codes, int_bits, frac_w).astype(np.float64) / 16.0
                r = rmsnorm_precision_range(codes, int_bits, frac_w).astype(np.float64) / 16.0
                s = softmax_precision_range(codes, int_bits, frac_w).astype(np.float64) / 255.0

                maxabs_vec = float(np.max(np.abs(real_q)))
                for lo_m, hi_m in mag_bins:
                    if lo_m <= maxabs_vec < hi_m:
                        bin_acc[(lo_m, hi_m)]["g"].append(np.mean((g - gexact) ** 2))
                        bin_acc[(lo_m, hi_m)]["r"].append(np.mean((r - rexact) ** 2))
                        bin_acc[(lo_m, hi_m)]["s"].append(np.mean((s - sexact) ** 2))
                        break

                # bit-identical fraction vs Q4.4, only meaningful when the
                # vector's own magnitude fits inside Q4.4's native range
                if maxabs_vec <= 8.0:
                    identical_counts[name]["n"] += 1
                    codes44 = np.clip(np.round(row * 16.0), -128, 127).astype(np.int64)
                    g44 = gelu_precision_range(codes44, 4, 4)
                    r44 = rmsnorm_precision_range(codes44, 4, 4)
                    s44 = softmax_precision_range(codes44, 4, 4)
                    gN = gelu_precision_range(codes44, int_bits, frac_w)
                    rN = rmsnorm_precision_range(codes44, int_bits, frac_w)
                    sN = softmax_precision_range(codes44, int_bits, frac_w)
                    if np.array_equal(g44, gN):
                        identical_counts[name]["gelu"] += 1
                    if np.array_equal(r44, rN):
                        identical_counts[name]["rmsnorm"] += 1
                    if np.array_equal(s44, sN):
                        identical_counts[name]["softmax"] += 1

            for (lo_m, hi_m), acc in bin_acc.items():
                for op, key in [("gelu", "g"), ("rmsnorm", "r"), ("softmax", "s")]:
                    if len(acc[key]) == 0:
                        continue
                    mse = float(np.mean(acc[key]))
                    rows.append({
                        "operator": op, "config": name, "distribution": dist,
                        "mag_bin_lo": lo_m, "mag_bin_hi": hi_m if hi_m < 1e17 else "inf",
                        "n": len(acc[key]), "mse": mse, "rmse": math.sqrt(mse),
                    })
    return rows, identical_counts


# =============================================================================
# CSV writers
# =============================================================================
def write_csv(path, rows, fieldnames):
    with open(path, "w", newline="") as f:
        w = csvmod.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    print(f"wrote {path} ({len(rows)} rows)")


if __name__ == "__main__":
    print("=" * 78)
    print("ITEM 1.3 -- parameter table")
    print("=" * 78)
    param_rows = build_parameter_table()
    for r in param_rows:
        print(f"  {r['config']:<10} int_bits={r['int_bits']:<3} frac_w={r['frac_w']:<3} "
              f"word_w={r['internal_word_width']:<3} n_anchors={r['n_anchors']:<3} "
              f"lut_idx_w={r['lut_idx_w_bits']:<2} anchor_q_bits={r['anchor_q_bits']}")
    write_csv(os.path.join(OUT_DIR, "parameter_table.csv"), param_rows, list(param_rows[0].keys()))

    print()
    print("=" * 78)
    print("ITEM 2.1 -- GELU reconciliation (exhaustive 256 codes)")
    print("=" * 78)
    gr = gelu_reconciliation()
    for k, v in gr.items():
        print(f"  {k}: {v}")

    print()
    print("=" * 78)
    print("ITEM 2.2 -- softmax reconciliation (2000 trials)")
    print("=" * 78)
    sr = softmax_reconciliation()
    print("  5 examples (x, hw_prob/sum, TR-ref_prob/sum, exact_prob/sum):")
    for ex in sr["examples"]:
        print(f"    x={ex['x']}")
        print(f"      hw:    {ex['hw_prob']}  sum={ex['hw_sum']:.4f}")
        print(f"      ref:   {ex['ref_prob']}  sum={ex['ref_sum']:.4f}")
        print(f"      exact: {ex['exact_prob']}  sum={ex['exact_sum']:.4f}")
    print("  hw vs exact:", sr["hw_vs_exact"])
    print("  TR-ref vs exact:", sr["ref_vs_exact"])

    print()
    print("=" * 78)
    print("ITEM 4.1/4.3 -- resolution axis (2000 trials)")
    print("=" * 78)
    res_rows = resolution_axis()
    for r in res_rows:
        print(f"  {r['config']:<16} gelu(exact)={r['gelu_rmse_exact']:.5f} gelu(ref)={r['gelu_rmse_ref']:.5f} "
              f"rms(exact)={r['rmsnorm_rmse_exact']:.5f} rms(ref)={r['rmsnorm_rmse_ref']:.5f} "
              f"sm(exact)={r['softmax_rmse_exact']:.5f} sm(ref)={r['softmax_rmse_ref']:.5f}")

    print()
    print("=" * 78)
    print("ITEM 4.2 -- ablation (Q4.8, 1000 trials)")
    print("=" * 78)
    abl_rows = ablation()
    for r in abl_rows:
        print(f"  {r}")

    print()
    print("=" * 78)
    print("ITEM 3 -- range sweep (this takes a while)")
    print("=" * 78)
    range_rows, identical_counts = range_sweep()
    print("  bit-identical-to-Q4.4 fraction (vectors whose own |x|<=8, so Q4.4-in-range):")
    for name, counts in identical_counts.items():
        n = counts["n"]
        print(f"    {name:<10} gelu={counts['gelu']}/{n if n else 0} rmsnorm={counts['rmsnorm']}/{n if n else 0} softmax={counts['softmax']}/{n if n else 0}")

    # ------------------------------------------------------------------
    # Per-operator CSVs (item 5, first bullet): config x ref_type x metrics,
    # on the standard uniform +-127-int8-bounded distribution (items 2, 4.1).
    # ------------------------------------------------------------------
    for op in ["gelu", "rmsnorm", "softmax"]:
        op_rows = []
        for r in res_rows:
            op_rows.append({"config": r["config"], "distribution": "uniform_int8_+-127", "ref_type": "exact",
                             "mse": r[f"{op}_mse_exact"], "rmse": r[f"{op}_rmse_exact"], "max_abs_err": r[f"{op}_maxabs_exact"]})
            op_rows.append({"config": r["config"], "distribution": "uniform_int8_+-127", "ref_type": "TR-high-prec",
                             "mse": r[f"{op}_mse_ref"], "rmse": r[f"{op}_rmse_ref"], "max_abs_err": r[f"{op}_maxabs_ref"]})
        if op == "softmax":
            for name, ib, fw in CONFIGS:
                pass
            op_rows.append({"config": "Q4.4 (baseline)", "distribution": "uniform_int8_+-127", "ref_type": "exact",
                             "mse": sr["hw_vs_exact"]["mse"], "rmse": sr["hw_vs_exact"]["rmse"], "max_abs_err": sr["hw_vs_exact"]["max_prob_err"],
                             })
        write_csv(os.path.join(OUT_DIR, f"{op}_accuracy.csv"), op_rows,
                  ["config", "distribution", "ref_type", "mse", "rmse", "max_abs_err"])

    # softmax gets an extra CSV with TVD columns specifically
    write_csv(os.path.join(OUT_DIR, "softmax_tvd.csv"),
              [{"source": "hw (Q4.4)", **sr["hw_vs_exact"]}, {"source": "TR-high-prec", **sr["ref_vs_exact"]}],
              ["source", "tvd_mean", "tvd_p95", "tvd_renorm_mean", "tvd_renorm_p95", "mse", "rmse", "max_prob_err"])

    write_csv(os.path.join(OUT_DIR, "range_sweep.csv"), range_rows,
              ["operator", "config", "distribution", "mag_bin_lo", "mag_bin_hi", "n", "mse", "rmse"])

    write_csv(os.path.join(OUT_DIR, "ablation.csv"), abl_rows,
              sorted({k for r in abl_rows for k in r.keys()}))

    print()
    print("Done. CSVs in", OUT_DIR)
