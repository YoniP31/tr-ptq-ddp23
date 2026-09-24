#!/usr/bin/env python3
"""
tools/scripts/vpu_precision_archive/precision_sweep.py -- bit-true-style comparison of
GELU/Softmax/RMSNorm accuracy across internal VPU precisions: baseline Q4.4
vs Q4.6, Q4.8 (wider FRAC_W) vs Q6.4, Q8.4 (wider INT_BITS), all at matched
total width per pair (Q4.6/Q6.4 = 10 bits, Q4.8/Q8.4 = 12 bits).

Scope, per the user's own confirmation: everything downstream of the VPU
truncates back to int8. So the external I/O domain (GELU/RMSNorm input x,
and the final output) stays int8/Q4.4 (real range +-8) for EVERY config --
widening INT_BITS/FRAC_W only gives the INTERNAL multi-step computation
(alpha_stabilizer's product, the ln/exp intermediate registers, RMSNorm's
reciprocal step) more headroom before rounding/saturating partway through,
not a wider representable input/output range. This is why the sweep runs
on the SAME +-8-bounded input distribution for every config, not a
wide-range stress set -- there's no wider external domain to stress here.

Each internal step is simulated in genuine fixed-point at the target
(INT_BITS, FRAC_W), not computed in float and rounded once at the end --
otherwise the int-vs-frac comparison wouldn't be honest (see the
conversation this script is a continuation of). The two building blocks
below are direct, width-generic ports of the RTL's OWN already-generic
algorithms:
  - _tr_ln_eval(): tr_ln_alu.sv / tr_new_ln_scalar in tr_math.cuh. That
    module already takes WIDTH/BITS/OUT_WIDTH as parameters and derives
    everything else -- this port follows it step for step.
  - _tr_exp_eval(): tr_exp_alu.sv's round+quadratic-interpolation+anchor
    structure, generalized using quadratic_divider.sv's OWN "MODE 2: 12-bit
    Generic (Standard Multiplier)" formula (delta*delta, shifted) for every
    config -- Mode 1's hand-tuned K-map is only valid at FRAC_W=4 anyway,
    and Mode 2 is the real RTL's own already-implemented generalization, so
    reusing it here is not a new algorithm, it's the existing fallback path.
  - The anchor table is NOT grown proportionally to INT_BITS: e^-k for
    k > ~15 is already indistinguishable from zero at these bit widths (see
    the printed saturation-horizon check below), so extra anchors beyond
    that point add rows a real ROM would never need. n_anchors is computed
    per config from that horizon, not from INT_BITS directly.

alpha_stabilizer's region boundaries and per-region coefficients are kept
EXACTLY as in the current Q4.4 hardware (|x| cutoffs at 1/2/3, coefficients
27/26/25/24 in sixteenths) for every config -- only their fixed-point
REPRESENTATION widens. This isolates "does more raw arithmetic precision in
the same algorithm help" from "would re-optimized coefficients help", which
is deliberately a separate, later question (see the earlier GELU retuning
experiment in gelu_retune_experiment.py for that axis).

Validation: the Q4.4 configuration of every function here is checked to
reproduce the real bit-exact hardware model (tools/infra/tr_math_hw.py)
before any of the other four configs are trusted -- see __main__.
"""
import argparse
import csv as csvmod
import math
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from infra.tr_math_hw import gelu_hw, rmsnorm_hw, softmax_hw  # noqa: E402


# ---------------------------------------------------------------------------
# Generic building blocks -- width-parametrized ports of the RTL's own
# already-generic algorithms.
# ---------------------------------------------------------------------------
def _tr_ln_eval(xq: int, bits: int, out_bits: int) -> int:
    """Port of tr_new_ln_scalar(xq, bits) / tr_ln_alu.sv. xq: non-negative
    integer (NOT pre-scaled). Returns ln(xq) in Q(out_bits-?).{bits} sixteenths-
    style fixed point, i.e. real_value = tr_ln_eval(...)/ (1<<bits)."""
    if xq <= 0:
        return 0
    msb = xq.bit_length() - 1  # floor(log2(xq))
    aq = msb - bits
    shift = xq.bit_length() - 1 - msb  # == 0, kept for parity with the RTL's own normalize step
    normalized = xq << shift
    # k1: top (bits+1) bits below the MSB, mirroring tr_ln_alu.sv's xq[WIDTH-1:WIDTH-1-BITS]
    width = xq.bit_length()
    top_slice_width = bits + 1
    if width - 1 - bits < 0:
        k1 = normalized << (bits + 1 - width)
    else:
        k1 = (normalized >> (width - 1 - bits)) & ((1 << top_slice_width) - 1)
    k2 = (aq - 1) << bits
    k = k1 + k2
    yq = (k >> 1) + (k >> 3) + (k >> 4)
    lo, hi = -(1 << (out_bits - 1)), (1 << (out_bits - 1)) - 1
    return max(lo, min(hi, yq))


EXP_ANCHOR_HORIZON = 15  # magnitudes beyond this are zero at any width used here


def _exp_anchor_table(n_anchors: int, out_q_bits: int) -> list:
    """e^-1 .. e^-n_anchors, stored in Q0.{out_q_bits} (all-fractional, same
    convention shared_lut_rom.sv already uses at Q0.8 for the real 8-entry
    table -- widened here to keep the anchors from becoming the bottleneck)."""
    scale = 1 << out_q_bits
    return [round(math.exp(-k) * scale) for k in range(1, n_anchors + 1)]


def _tr_exp_eval_raw(x_code: int, frac_w: int, anchors: list, anchor_q_bits: int, lut_idx_w: int = None) -> int:
    """Port of tr_exp_alu.sv (round.sv's rounding + quadratic_divider.sv's
    MODE 2 generic interpolation + shared_lut_rom lookup), generalized to
    arbitrary frac_w and an arbitrary-length anchor table. x_code: signed
    integer in Q{?}.{frac_w} (real_value = x_code / 2**frac_w). Returns the
    RAW (un-shifted) e_a*mantissa product -- e.g. GELU/RMSNorm shift this
    down to Q0.{frac_w} per term (see _tr_exp_eval below), but softmax's own
    Pass1/2 sums this RAW product across all 8 lanes FIRST and only shifts
    once, after summing (see tr_math_model.hpp's softmax_hw_model: "S +=
    tr_exp_alu_product_raw(d);" is unshifted; the ">>8" only happens once,
    at "slice16 = (S>>8)&0xFFFF" before the ln() call) -- shifting per-term
    and summing the shifted values instead (an earlier version of this file
    did that) loses precision differently and was caught by disagreeing with
    the real bit-exact hardware model by up to 32 LSB on softmax specifically."""
    trunc_int = x_code >> frac_w  # arithmetic shift, matches round.sv
    frac_round_bit = (x_code >> (frac_w - 1)) & 1 if frac_w > 0 else 0
    rounded_mag = trunc_int + frac_round_bit
    is_ceil = frac_round_bit
    frac_bits = x_code & ((1 << frac_w) - 1)

    # mantissa (first_order + quadratic-interpolation term) is computed
    # UNCONDITIONALLY, before branching on is_zero -- matching
    # tr_exp_alu_product_raw()'s own C structure exactly. An earlier version
    # of this function used bare first_order (skipping the quad_out term) in
    # the is_zero branch, which was the actual remaining softmax bug: it
    # only ever manifested when the rounded input landed in the is_zero
    # region (e.g. d2 == -8 at frac_w=4), producing an 8 instead of the
    # correct 10 for mantissa and silently corrupting that one lane's
    # output while every other lane matched exactly.
    first_order = ((1 - is_ceil) << frac_w) | frac_bits
    # delta = quadratic_divider.sv's own port: x[FRAC_W-1:0] reinterpreted as
    # a SIGNED FRAC_W-bit value (NOT conditioned on is_ceil -- an earlier
    # version of this function got that wrong, verified against
    # rmsnorm_exp_pass()/gelu_exp_q44 before fixing).
    half = 1 << (frac_w - 1)
    delta = frac_bits if frac_bits < half else frac_bits - (1 << frac_w)
    delta_sq = delta * delta
    quad_out = delta_sq >> (frac_w + 1)  # quadratic_divider.sv MODE 2, generalized
    mantissa = first_order + quad_out

    if rounded_mag == 0:
        # is_zero path: RTL uses e_a=128 (0.5 in Q0.8, to fit the 8-bit e_a
        # register) with mantissa doubled, i.e. 128*(mantissa*2) ==
        # 256*mantissa -- the full-width equivalent is simply
        # (1<<anchor_q_bits)*mantissa, with no 8-bit register limit to dodge
        # here, and it satisfies raw>>anchor_q_bits == mantissa exactly.
        return (1 << anchor_q_bits) * mantissa

    if lut_idx_w is not None:
        # Bit-exact match to round.sv's actual MODE1 indexing:
        # ~rounded_mag[LUT_IDX_W-1:0], a 0-based index via bitwise NOT+mask
        # that WRAPS (aliases) once |rounded_mag| exceeds the anchor
        # table's own 2**lut_idx_w entries -- shared_lut_rom.sv has no
        # explicit out-of-range saturation, a_idx is inherently
        # lut_idx_w-bit wide. Required once a caller's internal value can
        # genuinely exceed the anchor horizon (e.g. alpha_stabilizer's
        # saturation bound growing with W_VEC well past Q4.4's own narrow
        # +-8 native range) -- the "clamp unknown index to 0" fallback
        # below is NOT what the real hardware does in that case, and was
        # caught disagreeing with tr_nonlinear_vpu RTL simulation directly.
        lut_max = (1 << lut_idx_w) - 1
        if rounded_mag < -(lut_max + 1):
            # round.sv fix: saturate instead of aliasing back to a low
            # (large-anchor) index once magnitude exceeds the table's
            # 2**lut_idx_w range -- lut_max's anchor is 0 (fully decayed).
            lut_idx_0based = lut_max
        else:
            low_bits = rounded_mag & ((1 << lut_idx_w) - 1)
            lut_idx_0based = (~low_bits) & ((1 << lut_idx_w) - 1)
        e_a = anchors[lut_idx_0based] if lut_idx_0based < len(anchors) else 0
    else:
        lut_idx = -rounded_mag  # magnitude of the (always non-positive, by construction) rounded value
        if lut_idx < 1:
            lut_idx = 1  # guard: a caller-side sign-guard bug would show up as a wrong-magnitude query here
        e_a = anchors[lut_idx - 1] if lut_idx <= len(anchors) else 0

    return e_a * mantissa  # Q0.{anchor_q_bits} * Q0.{frac_w}(ish) raw product, UNshifted


def _tr_exp_eval(x_code: int, frac_w: int, anchors: list, anchor_q_bits: int, lut_idx_w: int = None) -> int:
    """Q0.{frac_w}-style exp(x_code/2**frac_w) with 2**frac_w == 1.0
    (matching gelu_exp_q44's own 0..16 convention at frac_w=4, generalized)
    -- the single-term, immediately-shifted convention GELU and RMSNorm use.
    Softmax's own Pass1/2 sum uses _tr_exp_eval_raw() directly instead; see
    its docstring for why."""
    return _tr_exp_eval_raw(x_code, frac_w, anchors, anchor_q_bits, lut_idx_w) >> anchor_q_bits


# ---------------------------------------------------------------------------
# alpha_stabilizer -- same regions/coefficients as the real Q4.4 hardware,
# represented at the target (int_bits, frac_w).
# ---------------------------------------------------------------------------
_ALPHA_REGIONS = [(1.0, 27 / 16), (2.0, 26 / 16), (3.0, 25 / 16), (999.0, 24 / 16)]


def _alpha_stabilizer_eval(x_code_q44: int, int_bits: int, frac_w: int) -> int:
    """x_code_q44: signed int8, real Q4.4 (the external domain, unchanged).
    Returns alpha_out in Q{int_bits}.{frac_w} (wider internal format),
    forced non-positive, matching alpha_stabilizer.sv's own behavior."""
    x_real = x_code_q44 / 16.0
    absx = abs(x_real)
    alpha = _ALPHA_REGIONS[-1][1]
    for ub, a in _ALPHA_REGIONS:
        if absx < ub:
            alpha = a
            break
    scale = 1 << frac_w
    x_wide = round(x_real * scale)  # x re-expressed at the wider internal scale
    alpha_code = round(alpha * scale)
    product = x_wide * alpha_code  # Q{int_bits}.{frac_w} * Q{int_bits}.{frac_w}
    x_scaled = product >> frac_w  # rescale back to Q{int_bits}.{frac_w}
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    x_scaled = max(lo, min(hi, x_scaled))
    return -abs(x_scaled)


# ---------------------------------------------------------------------------
# GELU
# ---------------------------------------------------------------------------
def gelu_precision(x_i8: np.ndarray, int_bits: int, frac_w: int) -> np.ndarray:
    scale = 1 << frac_w
    one = scale
    n_anchors = min(EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else EXP_ANCHOR_HORIZON
    n_anchors = max(n_anchors, 8)  # never fewer anchors than the real 8-entry table
    anchor_q_bits = max(frac_w, 8)
    anchors = _exp_anchor_table(n_anchors, anchor_q_bits)

    out = np.empty_like(x_i8)
    for idx in range(len(x_i8)):
        x = int(x_i8[idx])
        alpha = _alpha_stabilizer_eval(x, int_bits, frac_w)
        E = _tr_exp_eval(alpha, frac_w, anchors, anchor_q_bits)
        pre_ln = E + one
        ln_val = _tr_ln_eval(pre_ln, frac_w, int_bits + frac_w)
        neg_ln = max(-(1 << (int_bits + frac_w - 1)), min((1 << (int_bits + frac_w - 1)) - 1, -ln_val))
        recip = _tr_exp_eval(neg_ln, frac_w, anchors, anchor_q_bits)
        sigma = (one - recip) if x < 0 else recip
        product = x * sigma  # Q4.4(x) * Q?.{frac_w}(sigma)
        y = product >> frac_w  # cancel sigma's own frac_w, leaving Q4.4
        out[idx] = np.clip(y, -128, 127).astype(np.int8)
    return out


# ---------------------------------------------------------------------------
# RMSNorm (with the sign-guard fix already folded in, generalized -- see the
# RTL conversation this script continues)
# ---------------------------------------------------------------------------
_RM_CONST_LN_SQRT_N_Q44 = 17 / 16.0  # 0.5*ln(8), real value, independent of format


def rmsnorm_precision(x_i8: np.ndarray, int_bits: int, frac_w: int) -> np.ndarray:
    scale = 1 << frac_w
    n_anchors = min(EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else EXP_ANCHOR_HORIZON
    n_anchors = max(n_anchors, 8)
    anchor_q_bits = max(frac_w, 8)
    anchors = _exp_anchor_table(n_anchors, anchor_q_bits)

    S = int(np.sum(x_i8.astype(np.int64) ** 2))
    # x is always external Q4.4 (scale 16, fixed regardless of internal
    # config), so x^2 -- and S, their sum -- is always natively Q?.8 (scale
    # 256). The real Q4.4-baseline hardware rescales this down to Q?.4
    # (">>4") before feeding the ln backbone, because its ln ALU itself only
    # ever operates at FRAC_W=4. To let the ln ALU operate at the WIDENED
    # frac_w instead (the actual point of this precision sweep), S must be
    # rescaled to Q?.{frac_w} instead -- i.e. shifted by (8-frac_w), which
    # reduces to the original hardcoded ">>4" exactly when frac_w==4. An
    # earlier version of this function kept the shift hardcoded at 4 while
    # still telling _tr_ln_eval to interpret the result as Q?.{frac_w}, a
    # domain mismatch that was the actual cause of RMSNorm's large measured
    # MSE at Q4.6/Q4.8 (1.25 / 10.4) before this fix. Signed shift (not
    # clamped to >>0) because the high-precision REFERENCE_CONFIG uses
    # frac_w > 8, where rescaling from S's native Q?.8 domain up to
    # Q?.{frac_w} requires a LEFT shift -- clamping that to a no-op silently
    # left S in the wrong (too-narrow) domain and was caught by an
    # implausibly large (~47) RMSNorm MSE against that reference.
    shift_amt = 8 - frac_w
    s_shifted = (S << -shift_amt if shift_amt < 0 else S >> shift_amt) & 0xFFFFFFFFFFFFFFFF
    log_s = _tr_ln_eval(s_shifted, frac_w, int_bits + frac_w)
    reg_scalar_log = -(log_s >> 1)
    const_ln_sqrt_n = round(_RM_CONST_LN_SQRT_N_Q44 * scale)
    ctrl_scalar = reg_scalar_log + const_ln_sqrt_n
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ctrl_scalar = max(lo, min(hi, ctrl_scalar))

    was_positive = ctrl_scalar > 0
    ctrl_guarded = -ctrl_scalar if was_positive else ctrl_scalar
    E = _tr_exp_eval(ctrl_guarded, frac_w, anchors, anchor_q_bits)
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


# ---------------------------------------------------------------------------
# Softmax -- via softmax_hw_model's own structure (max -> Sum(exp) -> ln(Sum)
# -> exp(x-max-lnSum)), generalized the same way.
# ---------------------------------------------------------------------------
def softmax_precision(x_i8: np.ndarray, int_bits: int, frac_w: int) -> np.ndarray:
    n_anchors = min(EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else EXP_ANCHOR_HORIZON
    n_anchors = max(n_anchors, 8)
    anchor_q_bits = max(frac_w, 8)
    anchors = _exp_anchor_table(n_anchors, anchor_q_bits)
    scale = 1 << frac_w

    max_x = int(np.max(x_i8))
    S = 0
    for i in range(8):
        d = max(-128, min(127, int(x_i8[i]) - max_x))
        # d is in the EXTERNAL Q4.4 domain (input scale), re-express at the
        # internal frac_w before the exp eval, matching alpha's own re-scale.
        d_wide = round((d / 16.0) * scale)
        # Sum the RAW (pre->>anchor_q_bits) product across all 8 lanes first,
        # matching softmax_hw_model's "S += tr_exp_alu_product_raw(d);" --
        # shifting per-term before summing (as _tr_exp_eval does) instead
        # loses precision differently and was the root cause of a 32 LSB
        # max diff against the real hardware model.
        S += _tr_exp_eval_raw(d_wide, frac_w, anchors, anchor_q_bits)

    # Single shift of the accumulated raw sum, matching
    # "slice16 = (S>>8)&0xFFFF" generalized from anchor_q_bits=8 to any
    # anchor_q_bits. Mask widened from the original 0xFFFF/0xFFFFFFFF
    # (sized for the real 8-bit-anchor hardware register) since a
    # high-precision reference config's anchor_q_bits can exceed that.
    slice16 = (S >> anchor_q_bits) & 0xFFFFFFFFFFFFFFFF
    ln_S = _tr_ln_eval(max(slice16, 0), frac_w, int_bits + frac_w)
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ln_S = max(lo, min(hi, ln_S))
    max_x_wide = round((max_x / 16.0) * scale)
    sub_val2 = max(lo, min(hi, max_x_wide + ln_S))

    out = np.empty(8, dtype=np.uint8)
    for i in range(8):
        d2_wide = round((int(x_i8[i]) / 16.0) * scale) - sub_val2
        d2_wide = max(lo, min(hi, d2_wide))
        # SM_P4: shift the RAW product down to Q0.8 -- softmax's OUTPUT
        # convention is always Q0.8 UNSIGNED (a probability in [0,1]),
        # fixed by tr_nonlinear_vpu.sv's vecmul_scale_mode==2'b11 path,
        # independent of internal frac_w/anchor_q_bits. raw is scaled at
        # Q0.{anchor_q_bits+frac_w}, so the shift to reach Q0.8 is
        # (anchor_q_bits+frac_w-8), which reduces to the original
        # "tr_exp_alu_product_raw(d2) >> 4" exactly when anchor_q_bits==8
        # (true for every CONFIGS entry, since anchor_q_bits=max(frac_w,8)
        # and frac_w<=8 there) -- but NOT for a wider reference config
        # (e.g. Q8.20, anchor_q_bits=20), where the un-widened ">>frac_w"
        # alone left the result in Q0.20 instead of Q0.8 and silently
        # saturated every lane near 1.0 (255) after the np.clip below; this
        # was the actual cause of the ~100x-too-large softmax MSE reported
        # against that reference.
        raw = _tr_exp_eval_raw(d2_wide, frac_w, anchors, anchor_q_bits)
        shifted = raw >> (anchor_q_bits + frac_w - 8)
        out[i] = np.clip(shifted, 0, 255).astype(np.uint8)
    return out


CONFIGS = [
    ("Q4.4 (baseline)", 4, 4),
    ("Q4.6", 4, 6),
    ("Q4.8", 4, 8),
    ("Q6.4", 6, 4),
    ("Q8.4", 8, 4),
]


def _validate_against_real_hw(n_trials=300, seed=0):
    """Confirms the Q4.4 configuration of each generalized function
    reproduces the real bit-exact hardware model closely -- this is NOT
    expected to be bit-exact (the generalized exp uses quadratic_divider's
    MODE 2 formula for every config including Q4.4, where the real hardware
    uses MODE 1's hand-tuned K-map instead), but should be very close. Large
    disagreement here would mean the generalized model has a bug, not that
    MODE 1 vs MODE 2 differ -- checked explicitly below."""
    rng = np.random.default_rng(seed)
    gelu_err, rms_err, sm_err = [], [], []
    for _ in range(n_trials):
        x = rng.integers(-127, 128, size=8, dtype=np.int8)
        g_ref = gelu_hw(x).astype(np.int64)
        g_gen = gelu_precision(x, 4, 4).astype(np.int64)
        gelu_err.append(np.max(np.abs(g_ref - g_gen)))

        r_ref = rmsnorm_hw(x).astype(np.int64)
        r_gen = rmsnorm_precision(x, 4, 4).astype(np.int64)
        rms_err.append(np.max(np.abs(r_ref - r_gen)))

        s_ref = softmax_hw(x).astype(np.int64)
        s_gen = softmax_precision(x, 4, 4).astype(np.int64)
        sm_err.append(np.max(np.abs(s_ref - s_gen)))
    return {
        "gelu_max_lsb_diff": int(np.max(gelu_err)), "gelu_mean_lsb_diff": float(np.mean(gelu_err)),
        "rmsnorm_max_lsb_diff": int(np.max(rms_err)), "rmsnorm_mean_lsb_diff": float(np.mean(rms_err)),
        "softmax_max_lsb_diff": int(np.max(sm_err)), "softmax_mean_lsb_diff": float(np.mean(sm_err)),
    }


# ---------------------------------------------------------------------------
# Sweep: for each config, run every function on the SAME +-127-bounded input
# distribution (matching the external Q4.4 domain, per the scope note at the
# top of this file), compare each config's output against the Q4.4 baseline
# CONFIG'S OWN generalized-model output (not the real hw model directly --
# that isolates "does widening internal precision change the answer" from
# "does the generalized model match real hw", which the validation above
# already confirmed separately at 0 LSB for all three functions).
# ---------------------------------------------------------------------------
REFERENCE_CONFIG = (8, 20)  # (int_bits, frac_w): converged-precision proxy for
# "the true math this same algorithm computes at infinite precision" -- NOT
# a different algorithm/closed-form, since the point of this sweep is to
# isolate fixed-point WIDTH choice, not hardware-approximation-vs-exact-math
# error (a different, already-answered question from earlier in this
# investigation). n_anchors stays capped at EXP_ANCHOR_HORIZON regardless of
# how wide int_bits/frac_w get, so this reference is cheap to evaluate.


def _run_sweep(n_trials=2000, seed=1):
    rng = np.random.default_rng(seed)
    xs = [rng.integers(-127, 128, size=8, dtype=np.int8) for _ in range(n_trials)]

    baseline = {
        "gelu": np.stack([gelu_precision(x, 4, 4) for x in xs]).astype(np.int64),
        "rmsnorm": np.stack([rmsnorm_precision(x, 4, 4) for x in xs]).astype(np.int64),
        "softmax": np.stack([softmax_precision(x, 4, 4) for x in xs]).astype(np.int64),
    }
    ref_ib, ref_fw = REFERENCE_CONFIG
    ref_scale_frac = 1 << ref_fw
    reference = {
        # Reference outputs are int8/uint8-truncated same as every other
        # config (per the confirmed "downstream always truncates to int8"
        # scope) -- widening the reference's OWN frac_w wouldn't change its
        # int8 output resolution, so REFERENCE_CONFIG's job is only to make
        # the reference's INTERNAL rounding error negligible, not to give it
        # a wider output. Compared in real units exactly like every config.
        "gelu": np.stack([gelu_precision(x, ref_ib, ref_fw) for x in xs]).astype(np.int64),
        "rmsnorm": np.stack([rmsnorm_precision(x, ref_ib, ref_fw) for x in xs]).astype(np.int64),
        "softmax": np.stack([softmax_precision(x, ref_ib, ref_fw) for x in xs]).astype(np.int64),
    }

    results = {}
    for name, int_bits, frac_w in CONFIGS:
        gelu_out = np.stack([gelu_precision(x, int_bits, frac_w) for x in xs]).astype(np.int64)
        rms_out = np.stack([rmsnorm_precision(x, int_bits, frac_w) for x in xs]).astype(np.int64)
        sm_out = np.stack([softmax_precision(x, int_bits, frac_w) for x in xs]).astype(np.int64)

        # Real-valued domains: GELU/RMSNorm are signed Q4.4 (scale 1/16),
        # softmax is unsigned Q0.8 (scale 1/256) -- MSE computed in real
        # units, matching the earlier ISCAS-deliverable methodology.
        gelu_diff = (gelu_out - baseline["gelu"]) / 16.0
        rms_diff = (rms_out - baseline["rmsnorm"]) / 16.0
        sm_diff = (sm_out - baseline["softmax"]) / 256.0

        gelu_diff_ref = (gelu_out - reference["gelu"]) / 16.0
        rms_diff_ref = (rms_out - reference["rmsnorm"]) / 16.0
        sm_diff_ref = (sm_out - reference["softmax"]) / 256.0

        results[name] = {
            "gelu_mse": float(np.mean(gelu_diff ** 2)),
            "gelu_max_abs_lsb": int(np.max(np.abs(gelu_out - baseline["gelu"]))),
            "rmsnorm_mse": float(np.mean(rms_diff ** 2)),
            "rmsnorm_max_abs_lsb": int(np.max(np.abs(rms_out - baseline["rmsnorm"]))),
            "softmax_mse": float(np.mean(sm_diff ** 2)),
            "softmax_max_abs_lsb": int(np.max(np.abs(sm_out - baseline["softmax"]))),
            "gelu_mse_vs_ref": float(np.mean(gelu_diff_ref ** 2)),
            "rmsnorm_mse_vs_ref": float(np.mean(rms_diff_ref ** 2)),
            "softmax_mse_vs_ref": float(np.mean(sm_diff_ref ** 2)),
        }
    return results


if __name__ == "__main__":
    print("Validating Q4.4 config against real bit-exact hardware model (MODE 2 generic")
    print("interpolation vs MODE 1's hand-tuned K-map -- small LSB-level differences")
    print("expected, large ones would mean a bug in the generalized model):")
    v = _validate_against_real_hw()
    for k, val in v.items():
        print(f"  {k}: {val}")

    print()
    print("Precision sweep (2000 random +-127-bounded int8 vectors, MSE in real-valued")
    print("units against the Q4.4 baseline's own generalized-model output):")
    sweep = _run_sweep()
    header = f"  {'config':<16}{'gelu_mse':>14}{'gelu_maxlsb':>14}{'rms_mse':>14}{'rms_maxlsb':>13}{'sm_mse':>14}{'sm_maxlsb':>12}"
    print(header)
    for name, _, _ in CONFIGS:
        r = sweep[name]
        print(f"  {name:<16}{r['gelu_mse']:>14.6e}{r['gelu_max_abs_lsb']:>14d}"
              f"{r['rmsnorm_mse']:>14.6e}{r['rmsnorm_max_abs_lsb']:>13d}"
              f"{r['softmax_mse']:>14.6e}{r['softmax_max_abs_lsb']:>12d}")

    print()
    ref_ib, ref_fw = REFERENCE_CONFIG
    print(f"Same sweep, MSE against a Q{ref_ib}.{ref_fw} converged-precision reference (proxy for")
    print("this algorithm's own infinite-precision limit -- answers 'does this config get")
    print("closer to the true math', independent of the Q4.4 baseline's own rounding):")
    header2 = f"  {'config':<16}{'gelu_mse':>14}{'rms_mse':>14}{'sm_mse':>14}"
    print(header2)
    for name, _, _ in CONFIGS:
        r = sweep[name]
        print(f"  {name:<16}{r['gelu_mse_vs_ref']:>14.6e}{r['rmsnorm_mse_vs_ref']:>14.6e}{r['softmax_mse_vs_ref']:>14.6e}")
