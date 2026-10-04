#!/usr/bin/env python3
"""tr_vpu_model.py -- bit-true Python model of the tr_nonlinear_vpu datapath
(GELU, RMSNorm, Softmax) at any Q{int_bits}.{frac_w} format, plus the exact-math
references and input distributions used to measure its error.

This is the single live model. It replaces the precision_sweep.py /
precision_analysis{,_v2,_v3,_v4}.py chain (frozen in ../vpu_precision_archive/):
only the functions the current pipeline actually calls were carried over,
verbatim, with cleaner names. Users: gen_final.py (error tables, constants,
summary) and the tr_ptq testbench golden generators
(src/ips/tr_ptq/tb_soc/tr_nonlinear_vpu/gen_vpu_golden.py, gen_outlier_rtl_check.py).

Shipped-RTL semantics, all selectable/verified against the RTL:
  - exp/ln backbone: 8-entry Q0.8 anchor table (n_anchors=8, lut_idx_w=3) with the
    saturating out-of-range anchor index (round.sv)
  - RMSNorm sum of squares: 32-bit MAC accumulator wrap (acc_w=32), then a
    saturating W_MAC cast (w_mac_trunc_bits=W_MAC, w_mac_saturate=True)
  - alpha coefficients 27/26/25/24 sixteenths and ln(sqrt8)=17/16, both rescaled
    to each format's LSB
Bit-exact to the compiled tr_math_model.hpp at Q4.4 (see infra/tr_math_hw.py).
"""
import math

import numpy as np

EXP_ANCHOR_HORIZON = 15  # magnitudes beyond this are zero at any width used here
ALPHA_REGIONS = [(1.0, 27 / 16), (2.0, 26 / 16), (3.0, 25 / 16), (999.0, 24 / 16)]
LN_SQRT_N_SHIPPED = 17 / 16.0   # as-shipped 0.5*ln(8), real value, independent of format
LN_SQRT_N_TRUE = 0.5 * math.log(8)  # 1.0397207708...; the re-optimized constant, NOT the shipped one

# ---------------------------------------------------------------- exp / ln backbone
def ln_eval(xq: int, bits: int, out_bits: int) -> int:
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


def exp_anchor_table(n_anchors: int, out_q_bits: int) -> list:
    """e^-1 .. e^-n_anchors, stored in Q0.{out_q_bits} (all-fractional, same
    convention shared_lut_rom.sv already uses at Q0.8 for the real 8-entry
    table -- widened here to keep the anchors from becoming the bottleneck)."""
    scale = 1 << out_q_bits
    return [round(math.exp(-k) * scale) for k in range(1, n_anchors + 1)]


def exp_eval_raw(x_code: int, frac_w: int, anchors: list, anchor_q_bits: int, lut_idx_w: int = None) -> int:
    """Port of tr_exp_alu.sv (round.sv's rounding + quadratic_divider.sv's
    MODE 2 generic interpolation + shared_lut_rom lookup), generalized to
    arbitrary frac_w and an arbitrary-length anchor table. x_code: signed
    integer in Q{?}.{frac_w} (real_value = x_code / 2**frac_w). Returns the
    RAW (un-shifted) e_a*mantissa product -- e.g. GELU/RMSNorm shift this
    down to Q0.{frac_w} per term (see exp_eval below), but softmax's own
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

    return e_a * mantissa


def exp_eval(x_code: int, frac_w: int, anchors: list, anchor_q_bits: int, lut_idx_w: int = None) -> int:
    """Q0.{frac_w}-style exp(x_code/2**frac_w) with 2**frac_w == 1.0
    (matching gelu_exp_q44's own 0..16 convention at frac_w=4, generalized)
    -- the single-term, immediately-shifted convention GELU and RMSNorm use.
    Softmax's own Pass1/2 sum uses exp_eval_raw() directly instead; see
    its docstring for why."""
    return exp_eval_raw(x_code, frac_w, anchors, anchor_q_bits, lut_idx_w) >> anchor_q_bits


# ---------------------------------------------------------------- exact references / stimulus
def gelu_exact(x_real):
    return 0.5 * x_real * (1.0 + math.erf(x_real / math.sqrt(2.0)))


def silu_exact(x_real):
    """True SiLU/Swish: x * sigmoid(x), alpha=1 -- NOT what silu_model() below
    computes. silu_model() reuses alpha_stabilizer's GELU-tuned slope
    (alpha ~1.5-1.6875, piecewise), per tr_swiglu.sv's own header comment
    ("Passes 0-2 are identical to tr_gelu"). Comparing silu_model()'s output
    against THIS reference is what quantifies that gap -- continuous-math
    RMSE ~0.095, max ~0.16 over |x|<6 (see docs/llama_fpga_plan.md)."""
    return x_real / (1.0 + math.exp(-x_real))


def swiglu_exact(x_real, g_real):
    return silu_exact(x_real) * g_real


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


# ---------------------------------------------------------------- VPU operator models
def alpha_stabilizer_eval(x_code, int_bits, frac_w, ext_frac_w, regions=None):
    regions = regions if regions is not None else ALPHA_REGIONS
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


def silu_model(x_code, int_bits, frac_w, ext_frac_w, regions=None, n_anchors_override=None, lut_idx_w=None, anchor_q_bits_override=None):
    """x * sigma(alpha_stabilizer(x)) -- the stage shared bit-for-bit by
    gelu_model() and swiglu_model() below, matching tr_math_model.hpp's
    silu_hw_scalar (the GL_P1..GL_P3 / planned SW_P1..P3 sequence). NOTE:
    sigma() is sigmoid(alpha_stabilizer(x)), not sigmoid(x) -- see
    silu_exact()'s docstring for why this is a real approximation gap for
    SwiGLU, not just for GELU."""
    scale = 1 << frac_w
    one = scale
    n_anchors = n_anchors_override if n_anchors_override is not None else max(min(EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = anchor_q_bits_override if anchor_q_bits_override is not None else max(frac_w, 8)
    anchors = exp_anchor_table(n_anchors, anchor_q_bits)
    io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1

    out = np.empty(len(x_code), dtype=np.int64)
    for idx in range(len(x_code)):
        x = int(x_code[idx])
        alpha = alpha_stabilizer_eval(x, int_bits, frac_w, ext_frac_w, regions)
        E = exp_eval(alpha, frac_w, anchors, anchor_q_bits, lut_idx_w)
        pre_ln = E + one
        ln_val = ln_eval(pre_ln, frac_w, int_bits + frac_w)
        neg_ln = max(-(1 << (int_bits + frac_w - 1)), min((1 << (int_bits + frac_w - 1)) - 1, -ln_val))
        recip = exp_eval(neg_ln, frac_w, anchors, anchor_q_bits, lut_idx_w)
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


def gelu_model(x_code, int_bits, frac_w, ext_frac_w, regions=None, n_anchors_override=None, lut_idx_w=None, anchor_q_bits_override=None):
    return silu_model(x_code, int_bits, frac_w, ext_frac_w, regions, n_anchors_override, lut_idx_w, anchor_q_bits_override)


def swiglu_model(x_code, g_code, int_bits, frac_w, ext_frac_w, regions=None, n_anchors_override=None, lut_idx_w=None, anchor_q_bits_override=None, saturate=False):
    """silu_model(x) followed by one SS gate-multiply against g, [ext_frac_w]
    slice -- matches tr_math_model.hpp's swiglu_hw_model and the planned
    tr_soc_ctrl_int SW_P1..P4 opcode sequence (SHARED-CROSSBAR precision,
    i.e. GL_P1..GL_P3's BITS=4 ln step, NOT tr_swiglu.sv's own BITS=8 --
    see silu_model's/silu_hw_scalar's comments).

    saturate=False (default) matches the hardware AS SHIPPED today (wraps,
    like GELU/RMSNorm's own `vecmul_scale_mode==2'b01` cast -- see
    tr_nonlinear_vpu.sv). saturate=True models the NOT-YET-BUILT saturating
    cast variant (design doc change C) -- pass this only when explicitly
    measuring that hypothetical, not as the as-shipped reference."""
    silu = silu_model(x_code, int_bits, frac_w, ext_frac_w, regions, n_anchors_override, lut_idx_w, anchor_q_bits_override)
    word_w = int_bits + ext_frac_w
    io_lo, io_hi = -(1 << (word_w - 1)), (1 << (word_w - 1)) - 1
    out = np.empty(len(x_code), dtype=np.int64)
    for idx in range(len(x_code)):
        product = int(silu[idx]) * int(g_code[idx])
        y = product >> ext_frac_w
        if saturate:
            out[idx] = max(io_lo, min(io_hi, y))
            continue
        # swiglu_hw_scalar's final `(int8_t)(product >> 4)` is a C-style
        # WRAPPING cast (two's-complement truncation to word_w bits), NOT a
        # saturating clip -- unlike silu_model's own single-operand product
        # (which rarely overflows in practice), this second multiply
        # (silu * g, both up to +-127) overflows the word_w-bit range
        # routinely, and the real hardware wraps rather than saturates.
        # Confirmed by direct mismatch against the compiled swiglu_hw(): an
        # earlier version of this function saturated here and disagreed
        # with ~94% of random vectors.
        out[idx] = ((y + (1 << (word_w - 1))) % (1 << word_w)) - (1 << (word_w - 1))
    return out


def rmsnorm_model(x_code, int_bits, frac_w, ext_frac_w, const_value=None, n_anchors_override=None, lut_idx_w=None, w_mac_trunc_bits=None, anchor_q_bits_override=None, w_mac_saturate=False, acc_w=None):
    const_value = const_value if const_value is not None else LN_SQRT_N_SHIPPED
    scale = 1 << frac_w
    n_anchors = n_anchors_override if n_anchors_override is not None else max(min(EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = anchor_q_bits_override if anchor_q_bits_override is not None else max(frac_w, 8)
    anchors = exp_anchor_table(n_anchors, anchor_q_bits)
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
    log_s = ln_eval(s_shifted, frac_w, int_bits + frac_w)
    reg_scalar_log = -(log_s >> 1)
    const_ln_sqrt_n = round(const_value * scale)
    ctrl_scalar = reg_scalar_log + const_ln_sqrt_n
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ctrl_scalar = max(lo, min(hi, ctrl_scalar))
    was_positive = ctrl_scalar > 0
    ctrl_guarded = -ctrl_scalar if was_positive else ctrl_scalar
    E = exp_eval(ctrl_guarded, frac_w, anchors, anchor_q_bits, lut_idx_w)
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


def softmax_model(x_code, int_bits, frac_w, ext_frac_w, n_anchors_override=None, lut_idx_w=None, anchor_q_bits_override=None):
    n_anchors = n_anchors_override if n_anchors_override is not None else max(min(EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = anchor_q_bits_override if anchor_q_bits_override is not None else max(frac_w, 8)
    anchors = exp_anchor_table(n_anchors, anchor_q_bits)
    scale = 1 << frac_w
    io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1

    max_x = int(np.max(x_code))
    S = 0
    for i in range(8):
        d = max(io_lo, min(io_hi, int(x_code[i]) - max_x))
        d_wide = round(d * (scale / float(1 << ext_frac_w)))
        S += exp_eval_raw(d_wide, frac_w, anchors, anchor_q_bits, lut_idx_w)
    slice16 = (S >> anchor_q_bits) & 0xFFFFFFFFFFFFFFFF
    ln_S = ln_eval(max(slice16, 0), frac_w, int_bits + frac_w)
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ln_S = max(lo, min(hi, ln_S))
    max_x_wide = round(max_x * (scale / float(1 << ext_frac_w)))
    sub_val2 = max(lo, min(hi, max_x_wide + ln_S))

    out = np.empty(8, dtype=np.int64)
    for i in range(8):
        d2_wide = round(int(x_code[i]) * (scale / float(1 << ext_frac_w))) - sub_val2
        d2_wide = max(lo, min(hi, d2_wide))
        raw = exp_eval_raw(d2_wide, frac_w, anchors, anchor_q_bits, lut_idx_w)
        shifted = raw >> (anchor_q_bits + frac_w - 8)
        out[i] = max(0, min(255, shifted))
    return out, sub_val2


# ---------------------------------------------------------------- controller-side RMSNorm helpers
def rmsnorm_ctrl_raw(x_i8, int_bits, frac_w, const_value, w_mac_trunc_bits, saturate=True, acc_w=32):
    """Unclamped, W_VEC-bit-wrapping ctrl_scalar the real controller computes
    (tr_soc_ctrl_int.sv's RM_P3 does a plain W-bit signed add), with the
    same W_MAC saturation of S>>FRAC_W that tr_nonlinear_vpu.sv applies.
    Returns (raw_sum, in_range): vectors whose raw sum would overflow the
    W_VEC-bit register are excluded from RTL comparison (the model clamps,
    the controller wraps -- a controller-side property, not a VPU one)."""
    word_w = int_bits + frac_w
    S = int(np.sum(np.asarray(x_i8, dtype=np.int64) ** 2))
    if acc_w is not None:  # mac_array_engine's signed ACC_W accumulator wraps
        S = ((S + (1 << (acc_w - 1))) % (1 << acc_w)) - (1 << (acc_w - 1))
    shift_amt = 2 * frac_w - frac_w  # native mode: ext_frac_w == frac_w
    sh_signed = S << -shift_amt if shift_amt < 0 else S >> shift_amt
    s_shifted = sh_signed & 0xFFFFFFFFFFFFFFFF
    if w_mac_trunc_bits is not None:
        if saturate:  # rms_s_sat in tr_nonlinear_vpu.sv
            mx = (1 << w_mac_trunc_bits) - 1
            s_shifted = mx if sh_signed > mx else (sh_signed & mx)
        else:
            s_shifted = s_shifted & ((1 << w_mac_trunc_bits) - 1)
    log_s = ln_eval(s_shifted, frac_w, int_bits + frac_w)
    reg_scalar_log = -(log_s >> 1)
    raw_sum = reg_scalar_log + round(const_value * (1 << frac_w))
    lo_w, hi_w = -(1 << (word_w - 1)), (1 << (word_w - 1)) - 1
    return raw_sum, (lo_w <= raw_sum <= hi_w)


def rmsnorm_is_decay_only(x_i8, int_bits, frac_w, const_value, w_mac_trunc_bits=16):
    raw, ok = rmsnorm_ctrl_raw(x_i8, int_bits, frac_w, const_value, w_mac_trunc_bits)
    return ok and raw <= 0


def rmsnorm_is_growth(x_i8, int_bits, frac_w, const_value, w_mac_trunc_bits=16):
    raw, ok = rmsnorm_ctrl_raw(x_i8, int_bits, frac_w, const_value, w_mac_trunc_bits)
    return ok and raw > 0
