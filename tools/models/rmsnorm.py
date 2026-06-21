"""
models/rmsnorm.py — Bit-accurate Python model of the hardware VPU RMSNorm.

The VPU executes a 4-pass fixed-point sequence:
  Pass 1  MAC SS      : S = Σ x[i]²  (INT32 dot product)
  Pass 2  Backbone ln : log_S = tr_ln_alu(S[19:4]);  reg_log = -(log_S >> 1)
  Pass 3  Backbone exp: ctrl = reg_log + CONST_LN_SQRT_N(17);
                        InvRMS = (e_a * mantisa) >> 8  [UU vecmul, >>8]
  Pass 4  VecMul SU   : out[i] = (x[i] * InvRMS) >> 4

CONST_LN_SQRT_N = 17  ≈  ln(√8) * 16  in Q4.4

The exp backbone LUT covers e^(-1)..e^(-6) (all anchors negative). The
computation is only numerically meaningful when ctrl < 0, which requires
  Σx² > ~3000  (average |x[i]| ≳ 20 for N=8 elements).
For smaller amplitudes the backbone saturates to ~0 giving zero output.
"""

import numpy as np

# ── Shared exp LUT (same as in shared_lut_rom.sv) ────────────────────────────
# LUT[k] ≈ round(exp(-k-1) * 256),  k = 0..7
_EXP_LUT = [94, 35, 13, 5, 2, 1, 0, 0]


def _tr_ln_alu(xq: int) -> int:
    """
    Bit-exact tr_ln_alu: WIDTH=16, BITS=4, OUT_WIDTH=8.
    Input: unsigned 16-bit integer.
    Output: INT8 approximation of ln(xq / 2^4) in Q4.4.
    """
    WIDTH, BITS, OUT_WIDTH = 16, 4, 8
    xq = xq & 0xFFFF
    if xq == 0:
        return 0
    msb = xq.bit_length() - 1          # position of highest set bit
    aq  = msb - BITS                    # signed
    # Normalise: shift xq so its MSB lands at bit WIDTH-1
    normalized = (xq << (WIDTH - 1 - msb)) & 0xFFFF
    # k1 = {0, normalized[WIDTH-1 : WIDTH-1-BITS]} — always positive (sign bit=0)
    k1 = (normalized >> (WIDTH - 1 - BITS)) & ((1 << (BITS + 1)) - 1)
    k2 = (aq - 1) << BITS               # signed
    k  = k1 + k2                        # signed
    # yq ≈ k * (0.5 + 0.125 + 0.0625) = k * 0.6875  via arithmetic right shifts
    yq_full = (k >> 1) + (k >> 3) + (k >> 4)
    return max(-128, min(127, yq_full))


def _tr_exp_backbone(x: int) -> int:
    """
    Bit-exact backbone exp for tr_exp_alu (WIDTH=8, FRAC_W=4, LUT_IDX_W=3, ITER=2)
    followed by UU vecmul >> 8 (as done in RM_P3).

    Input:  INT8 Q4.4 value (ctrl_scalar_sub_val = reg_scalar_log + 17).
    Output: 8-bit unsigned InvRMS (e_a * mantisa) >> 8.
    """
    FRAC_W, LUT_IDX_W = 4, 3
    x = int(np.int8(x))                  # ensure INT8

    # ── round module ─────────────────────────────────────────────────────────
    trunc_int      = x >> FRAC_W         # signed integer part (arithmetic shift)
    frac_round_bit = (x >> (FRAC_W - 1)) & 1   # bit FRAC_W-1 (the 0.5 fractional bit)
    is_ceil        = frac_round_bit
    rounded_mag    = trunc_int + is_ceil  # signed
    is_zero        = (rounded_mag == 0)
    lut_idx        = (~rounded_mag) & ((1 << LUT_IDX_W) - 1)   # 3-bit NOT
    e_a            = _EXP_LUT[lut_idx]   # 8-bit unsigned

    # ── quadratic_divider (MODE 1: 8-bit, FRAC_W=4) ──────────────────────────
    delta_raw = x & 0xF                  # x[FRAC_W-1:0] (lower 4 bits, unsigned)
    b3 = (delta_raw >> 3) & 1
    b2 = (delta_raw >> 2) & 1
    b1 = (delta_raw >> 1) & 1
    b0 =  delta_raw       & 1
    y1 = b3 & (~b2 & 1) & (~b1 & 1) & (~b0 & 1)
    y0 = ((~b3 & 1) & b2 & b1) | (b3 & (~b2 & 1) & (~b1 & 1) & b0) | \
         (b3 & (~b2 & 1) & b1 & (~b0 & 1))
    xa_square = ((y1 & 1) << 1) | (y0 & 1)   # 4-bit, only 2 bits used

    # ── mantisa (ITER=2) ─────────────────────────────────────────────────────
    first_order  = ((~is_ceil & 1) << FRAC_W) | delta_raw  # 5-bit
    second_order = (first_order + xa_square) & 0x3F         # 6-bit
    mantisa      = second_order & 0xFF                      # {2'b00, second_order}

    # ── UU vecmul (mux_vecmul_a_sel=11, mux_vecmul_b_sel=10), scale >>8 ─────
    if is_zero:
        va = 128                         # special anchor for x ≈ 0
        vb = (mantisa << 1) & 0xFF      # doubled mantisa
    else:
        va = e_a & 0xFF
        vb = mantisa & 0xFF

    # $signed({1'b0, va}) * $signed({1'b0, vb}) → UU unsigned product
    product = va * vb                   # up to 16-bit positive
    return (product >> 8) & 0xFF        # [15:8]


def rmsnorm_hw(x: np.ndarray) -> np.ndarray:
    """
    Bit-accurate hardware VPU RMSNorm over N=8 elements.

    x     : (8,) INT8 array
    returns: (8,) INT8 array

    CONST_LN_SQRT_N = 17 is hardcoded in the RTL for N=8.
    For numerically valid results require Σx² > ~3000 (|x[i]| ≳ 20 on average).
    """
    CONST_LN_SQRT_N = 17
    assert len(x) == 8, "Hardware RMSNorm is designed for exactly N=8 elements"
    x = np.asarray(x, dtype=np.int8)

    # Pass 1: S = Σ x[i]²  (INT32 SS MAC)
    S = int(sum(int(xi) ** 2 for xi in x))

    # Pass 2: backbone on S[19:4], post_ln -0.5 * y → reg_scalar_log
    s_shifted = (S >> 4) & 0xFFFF
    log_s     = _tr_ln_alu(s_shifted)            # INT8 Q4.4
    shifted   = log_s >> 1                        # arithmetic right shift
    reg_scalar_log = max(-128, min(127, -shifted)) # INT8

    # Pass 3: exp(reg_scalar_log + CONST_LN_SQRT_N) → InvRMS (uint8)
    ctrl_scalar = reg_scalar_log + CONST_LN_SQRT_N
    ctrl_scalar = max(-128, min(127, ctrl_scalar)) # INT8
    inv_rms = _tr_exp_backbone(ctrl_scalar)        # 0..255 unsigned

    # Pass 4: out[i] = (x[i] * InvRMS) >> 4  [SU vecmul, scale [11:4]]
    # SystemVerilog W_VEC' cast truncates (not saturates) to 8 bits.
    out = np.zeros(8, dtype=np.int8)
    for i in range(8):
        xi      = int(x[i])
        product = xi * inv_rms          # signed × unsigned
        shifted = product >> 4          # arithmetic right shift
        out[i]  = np.int8(shifted)      # truncate to INT8 (wraps on overflow)
    return out