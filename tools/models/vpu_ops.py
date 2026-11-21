"""tools/models/vpu_ops.py -- RMSNorm, SwiGLU and softmax-attention as models of ONE shared VPU datapath, driven by a
small Knobs record. This is the reference the CUDA port should follow (docs/llama/hardware-spec.md).

Sharing is structural: every operator calls the same ln_unit(); there is no per-operator ln. The exp backbone is the
existing tr_vpu_model one. Operators are plain integer pipelines; each knob is visible where it is used.
"""
import math
import os
import sys
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Optional

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import tr_vpu_model as _vpu  # noqa: E402

from models.vpu_softmax_attn import attention_vpu  # noqa: E402

FW = 4                                   # shared Q4.4 fractional bits


def rms_log2n(n: int) -> int:
    """Value written to RMS_LOG2N for a row of n elements: ceil(log2 n). The mean is a right shift by this amount, so a row whose length is not
    a power of two is averaged over 2^ceil(log2 n) >= n elements and the result must be corrected by rms_corr(n) (folded into gamma)."""
    return max(int(n) - 1, 0).bit_length()


def rms_corr(n: int) -> np.float32:
    """Correction factor sqrt(n / 2^ceil(log2 n)) applied (last, in float32) to the gamma-scaled RMSNorm output of a row of n elements:
    the hardware divides the sum of squares by 2^ceil(log2 n) instead of n, so its inverse rms is too large by sqrt(2^ceil(log2 n) / n).
    1.0 exactly for a power of two. A fixed float32 Newton iteration (no libm), mirrored in tr_llama.c::_rms_corr."""
    r = np.float32(n) / np.float32(1 << rms_log2n(n))
    s = np.float32(1.0)
    for _ in range(6):
        s = np.float32(0.5) * (s + r / s)
    return np.float32(s)
_ANCH8 = _vpu.exp_anchor_table(8, 8)


@dataclass(frozen=True)
class Knobs:
    # ---- shared ln unit (tr_ln_alu) ----
    ln_mode: str = "pwl"                 # 'shipped' (3 floored shifts) | 'fix1' (one rounded x11/16) | 'pwl' (piecewise-linear mantissa)
    ln_segments: int = 2                 # pwl only: 1, 2, 4
    ln_coef_bits: Optional[int] = None   # pwl only: fractional bits of slope/intercept/ln2 constants (None = float)
    ln_zero_one: bool = False            # pwl only: force the first segment's intercept to 0 so that ln(1) = 0 exactly
    ln_unified_bits: Optional[int] = None  # None: each operator uses its own BITS; int: ONE ln unit of this BITS
    ln_out_bits: Optional[int] = None    # None: unit BITS + 4
    # ---- RMSNorm ----
    rms_k: int = 3                       # extra fractional bits of the mean fed to ln
    rms_inv_cap: int = 0                 # 0 = off. RECOMMENDED/FALLBACK use 4095 (hardware inv_rms register is 12 bits: growth-branch reciprocal is capped (unreachable for max|x|=127 rows)
    rms_inv_bits: int = 8                # extra bits kept on inv_rms (0 = narrow exp, 8 = full raw product)
    rms_dynamic_shift: bool = True       # output shift = bit_length(inv_rms) (else fixed Q4.4, clip |x/rms|<=8)
    rms_round: bool = True               # rounded mean shift and halving (else floor)
    rms_w_mac: int = 16
    rms_unit: str = "ln"                 # 'ln': inverse rms from the shared ln / exp backbone; 'rsq': dedicated reciprocal-sqrt unit (rsq_inv)
    rsq_t: int = 4                       # rsq: mantissa index bits of the table (2 x 2^t entries: the parity of log2 n - k is the top index bit)
    rsq_w: int = 12                      # rsq: entry width, one integer bit (entries < 2) and rsq_w - 1 fractional bits
    rsq_src: str = "sum"                 # rsq input: 'sum' = the sum of squares S; 'mk' = the rounded, W_MAC-saturated mean the ln lane sees (shares its
                                         # leading-one detector and normalizer: msb and the top rsq_t mantissa bits of mk index the table)
    rms_out_frac: int = 4                # fractional bits of the output code (4: Q4.4)
    rms_out_bits: int = 8                # width of the output code (clip to the signed range)
    # ---- SwiGLU ----
    sw_frac_w: int = 6                   # fractional bits of the sigmoid chain (alpha / exp / ln)
    sw_scratch_bits: Optional[int] = None  # None: silu product kept wide; n: stored in n signed bits between passes
    sw_gain: str = "dynamic"             # 'none' | 'static' | 'dynamic' (exact row max of |prod|, needs 2 passes) |
                                         # 'bound' (max|silu| * max|up| over the row) | 'bound_xmax' (silu at the largest gate code)
    sw_gain_max: int = 12                # upper clip of the row gain exponent e. RECOMMENDED/FALLBACK use 10 (= FRAC_W+4: shift >= 0, no left shift in hardware; real rows have e in [-3, 2])
    sw_gain_offset: int = 0              # added to the gain exponent for 'bound*' modes (>0 accepts rare saturation)
    sw_online_start: Optional[int] = None  # 'online' mode: None = start at the maximum gain, else bound gain + this
    sw_sigma: str = "chain"              # 'chain': 256-entry table of the ln / exp chain; 'sym': sigma(|x|) table with the low sw_sigma_drop bits of |x|
                                         # dropped (bucket midpoint, correctly rounded), negative codes use 2^fw - table
    sw_sigma_drop: int = 1
    sw_out_bits: int = 8                 # width of the output code (the row gain is chosen so that the largest |prod| fits)
    # ---- softmax tile / attention ----
    sm_renorm: bool = False
    sm_tile_skip: bool = True


# Best accuracy under the shared-datapath constraint: ONE ln unit (B=6) for all three operators, all must-haves on.
RECOMMENDED = Knobs(ln_mode="pwl", ln_segments=2, ln_coef_bits=8, ln_unified_bits=6,
                    rms_k=2, rms_inv_bits=4, rms_inv_cap=4095, rms_dynamic_shift=False, rms_round=True,
                    sw_frac_w=6, sw_scratch_bits=12, sw_gain="dynamic", sw_gain_max=10, sm_renorm=False, sm_tile_skip=True)
# Candidate hardware of docs/llama/accuracy-study.md: reciprocal-sqrt unit (32 x 12 b, parity folded), 12-bit RMSNorm (Q5.7) and
# SwiGLU output codes, 64-entry symmetric sigma table. Whole firmware path +1.60% perplexity (36 x 256 tokens, baseline exact).
HW = replace(RECOMMENDED, rms_unit="rsq", rsq_src="mk", rsq_t=5, rsq_w=12, rms_out_frac=6, rms_out_bits=12, sw_sigma="sym", sw_sigma_drop=1, sw_out_bits=12)
# Cheapest setting of every knob that stays close to RECOMMENDED: 1-segment ln, B=5, FRAC_W=5, k=1, 10-bit silu scratch.
FALLBACK = Knobs(ln_mode="pwl", ln_segments=1, ln_coef_bits=6, ln_unified_bits=5,
                 rms_k=1, rms_inv_bits=4, rms_inv_cap=4095, rms_dynamic_shift=False, rms_round=True,
                 sw_frac_w=5, sw_scratch_bits=10, sw_gain="dynamic", sw_gain_max=10, sm_renorm=False, sm_tile_skip=True)


# ---------------------------------------------------------------- shared ln unit
@lru_cache(maxsize=None)
def _segments(n, zero_first=False):
    edges = np.linspace(0.0, 1.0, n + 1)
    grids = [np.linspace(edges[i], edges[i + 1], 2000, endpoint=False) for i in range(n)]
    segs = [tuple(np.polyfit(g, np.log1p(g), 1)) for g in grids]
    if zero_first:                                   # least-squares line through the origin: ln(1+0) = 0 exactly
        g = grids[0]
        segs[0] = (float(np.sum(g * np.log1p(g)) / np.sum(g * g)), 0.0)
    return segs


def _ln_core(xq: int, bits: int, out_bits: int, K: Knobs) -> int:
    """ln(xq / 2^bits) * 2^bits, one physical ln unit: MSB find, top bits+1 mantissa bits, then K.ln_mode."""
    if xq <= 0:
        return 0
    msb = xq.bit_length() - 1
    aq = msb - bits
    width = xq.bit_length()
    k1 = (xq << (bits + 1 - width)) if width - 1 - bits < 0 else (xq >> (width - 1 - bits)) & ((1 << (bits + 1)) - 1)
    if K.ln_mode == "shipped":
        k = k1 + ((aq - 1) << bits)
        yq = (k >> 1) + (k >> 3) + (k >> 4)
    elif K.ln_mode == "fix1":
        k = k1 + ((aq - 1) << bits)
        yq = (k * 11 + 8) >> 4
    else:
        fk = k1 - (1 << bits)                                    # mantissa fraction f * 2^bits
        lg = int(math.log2(K.ln_segments))
        seg = (fk >> (bits - lg)) if bits >= lg else 0
        a, b = _segments(K.ln_segments, K.ln_zero_one)[seg]
        if K.ln_coef_bits is None:
            yq = round((aq * math.log(2) + a * (fk / float(1 << bits)) + b) * (1 << bits))
        else:
            c = K.ln_coef_bits
            A, B, L = round(a * (1 << c)), round(b * (1 << c)), round(math.log(2) * (1 << c))
            yq = (aq * L * (1 << bits) + A * fk + B * (1 << bits) + (1 << (c - 1))) >> c
    lo, hi = -(1 << (out_bits - 1)), (1 << (out_bits - 1)) - 1
    return max(lo, min(hi, yq))


def ln_unit(xq: int, op_bits: int, K: Knobs) -> int:
    """The shared ln unit as seen by one operator whose input has op_bits fractional bits. With K.ln_unified_bits the
    unit's BITS is fixed; the operator shifts its input to the unit's scale and rounds the result back."""
    B = K.ln_unified_bits or op_bits
    out_bits = K.ln_out_bits or (B + 4)
    xin = (xq << (B - op_bits)) if B >= op_bits else (xq >> (op_bits - B))
    y = _ln_core(xin, B, out_bits, K)
    d = B - op_bits
    return ((y + (1 << (d - 1))) >> d) if d > 0 else (y << -d)


def _ln_key(K):
    return (K.ln_mode, K.ln_segments, K.ln_coef_bits, K.ln_unified_bits, K.ln_out_bits, K.ln_zero_one)


# ---------------------------------------------------------------- RMSNorm
@lru_cache(maxsize=None)
def rsq_table(t: int, w: int) -> np.ndarray:
    """int64 [2, 2^t]: entry [p][i] = round(2^(w-1) * c_p / sqrt(1 + (i + 1/2) / 2^t)), c_0 = 1, c_1 = sqrt(2) (round half up)."""
    i = np.arange(1 << t, dtype=np.float64)
    f = 1.0 / np.sqrt(1.0 + (i + 0.5) / (1 << t))
    return np.stack([np.floor((1 << (w - 1)) * f + 0.5), np.floor((1 << (w - 1)) * f * math.sqrt(2.0) + 0.5)]).astype(np.int64)


def rsq_inv(S: int, log2n: int, K: Knobs) -> int:
    """The reciprocal-sqrt unit: inverse-rms register 2^(FW+rms_inv_bits) * 2^FW / rms (rms in int8-code units), from the sum of squares S of
    a row of 2^log2n codes. S = 2^k (1 + f): k = leading-one position, i = top rsq_t bits of f; d = log2n - k; p = d & 1; e = d >> 1;
    inv = round_half_up(table[p][i] * 2^(FW + rms_inv_bits + 4 + e - (rsq_w - 1))), capped at rms_inv_cap (12 bits)."""
    t, w = K.rsq_t, K.rsq_w
    S = max(int(S), 1)
    k = S.bit_length() - 1
    i = ((S << t) >> k) & ((1 << t) - 1)
    d = log2n - k
    sh = FW + K.rms_inv_bits + 4 + (d >> 1) - (w - 1)
    v = int(rsq_table(t, w)[d & 1][i])
    inv = (v << sh) if sh >= 0 else ((v + (1 << (-sh - 1))) >> -sh)
    return min(inv, K.rms_inv_cap) if K.rms_inv_cap else inv


def rsq_inv_mk(mk: int, K: Knobs) -> int:
    """The same unit fed by the rounded mean mk = S >> (FW + log2n - rms_k) (what the ln lane receives): mk = 2^k (1 + f), i = top rsq_t bits of f,
    rms_code^2 = mk * 2^(FW - rms_k), so inv = 2^(FW+inv_bits+4) * 2^(d/2) / sqrt(1+f) with d = -(FW - rms_k) - k; p = d & 1 (= k & 1 for FW - rms_k even)."""
    t, w = K.rsq_t, K.rsq_w
    m = max(int(mk), 1)
    k = m.bit_length() - 1
    i = ((m << t) >> k) & ((1 << t) - 1)
    d = -(FW - K.rms_k) - k
    sh = FW + K.rms_inv_bits + 4 + (d >> 1) - (w - 1)
    v = int(rsq_table(t, w)[d & 1][i])
    inv = (v << sh) if sh >= 0 else ((v + (1 << (-sh - 1))) >> -sh)
    return min(inv, K.rms_inv_cap) if K.rms_inv_cap else inv


def rms_trace(x_code: np.ndarray, K: Knobs = RECOMMENDED) -> dict:
    """The scalar part of RMSNorm for one int8 code vector (= what the tiled hardware flow computes once per row):
    S (sum of squares, accumulated across tiles), mk (rounded mean at FW+k fractional bits, W_MAC-saturated), log_s
    (ln at Q4.4), half (-0.5 ln, rounded), growth (sign-guard flip), ew (exp result at 8 fractional bits) and inv (wide
    inv_rms, the register the apply tiles multiply by)."""
    n = x_code.shape[0]
    log2n = rms_log2n(n)
    k = K.rms_k
    S = int(np.sum(x_code.astype(np.int64) ** 2))
    if K.rms_unit == "rsq":
        if K.rsq_src == "mk":
            shift = FW + log2n - k
            mk = min((((S + (1 << (shift - 1))) >> shift) if K.rms_round else (S >> shift)) & 0xFFFFFFFF, (1 << K.rms_w_mac) - 1)
            return dict(S=S, mk=mk, inv=rsq_inv_mk(mk, K))
        return dict(S=S, inv=rsq_inv(S, log2n, K))
    shift = FW + log2n - k
    mk = ((S + (1 << (shift - 1))) >> shift) if K.rms_round else (S >> shift)
    mk = min(mk & 0xFFFFFFFF, (1 << K.rms_w_mac) - 1)
    lsk = ln_unit(mk, FW + k, K)
    log_s = ((lsk + (1 << (k - 1))) >> k) if (k > 0 and K.rms_round) else (lsk >> k)
    half = -((log_s + 1) >> 1) if K.rms_round else -(log_s >> 1)
    ctrl = max(-(1 << (2 * FW - 1)), min((1 << (2 * FW - 1)) - 1, half))
    growth = ctrl > 0
    guarded = -ctrl if growth else ctrl
    b = K.rms_inv_bits
    e_raw = _vpu.exp_eval_raw(guarded, FW, _ANCH8, 8, 3)
    ew = e_raw >> (8 - b)
    if growth:
        inv = ((1 << (2 * FW + 2 * b)) + (ew >> 1)) // max(ew, 1)
        if K.rms_inv_cap:
            inv = min(inv, K.rms_inv_cap)
        if b == 0:
            inv = min(inv, (1 << (2 * FW - 1)) - 1)
    else:
        inv = ew
    return dict(S=S, mk=mk, log_s=log_s, half=half, growth=growth, ew=ew, inv=inv)


def rmsnorm(x_real: np.ndarray, gamma: np.ndarray, K: Knobs = RECOMMENDED) -> np.ndarray:
    """RMSNorm over one token vector (any length that is a multiple of 8; non-powers of two are corrected by rms_corr). Returns float rmsnorm(x)*gamma; the output of the hardware
    is the int8 code y_code at per-token scale (returned already multiplied by that scale)."""
    in_scale = np.max(np.abs(x_real)) / 127.0
    x_code = np.clip(np.round(x_real / in_scale), -128, 127).astype(np.int64)
    inv = rms_trace(x_code, K)["inv"]
    b = K.rms_inv_bits
    c = float(rms_corr(x_code.shape[0]))
    if K.rms_unit == "rsq":
        so, lim = FW + b + 4 - K.rms_out_frac, 1 << (K.rms_out_bits - 1)
        y = np.clip((x_code * inv + (1 << (so - 1))) >> so, -lim, lim - 1)
        return y.astype(np.float64) / (1 << K.rms_out_frac) * gamma * c
    if K.rms_dynamic_shift:
        sh = max(1, int(inv).bit_length())
        y = np.clip((x_code * inv + (1 << (sh - 1))) >> sh, -128, 127)
        return y.astype(np.float64) * (2.0 ** sh / (256.0 * (1 << b))) * gamma * c
    sh = FW + b
    y = np.clip((x_code * inv + ((1 << (sh - 1)) if K.rms_round else 0)) >> sh, -128, 127)
    return y.astype(np.float64) / (1 << FW) * gamma * c


# ---------------------------------------------------------------- SwiGLU
@lru_cache(maxsize=None)
def _sigma_table(fw: int, lnkey) -> np.ndarray:
    K = Knobs(ln_mode=lnkey[0], ln_segments=lnkey[1], ln_coef_bits=lnkey[2], ln_unified_bits=lnkey[3], ln_out_bits=lnkey[4], ln_zero_one=lnkey[5])
    aq = max(fw, 8)
    anch = _vpu.exp_anchor_table(8, aq)
    tab = np.zeros(256, dtype=np.int64)
    for x in range(-128, 128):
        a = _vpu.alpha_stabilizer_eval(x, 4, fw, 4, [(999.0, 1.0)])          # flat alpha = 1 -> -|x|
        e = _vpu.exp_eval(a, fw, anch, aq, None)
        lv = ln_unit(e + (1 << fw), fw, K)
        nl = max(-(1 << (3 + fw)), min((1 << (3 + fw)) - 1, -lv))
        rc = _vpu.exp_eval(nl, fw, anch, aq, None)
        tab[x + 128] = ((1 << fw) - rc) if x < 0 else rc
    return tab


@lru_cache(maxsize=None)
def _sigma_table_sym(fw: int, drop: int) -> np.ndarray:
    """int64 [256] (index = gate code + 128) of the symmetric bucketed sigmoid: 2^(7-drop) entries sigma(bucket midpoint / 16) rounded to fw
    fractional bits (half up) for the buckets of |x| >> drop (|x| = 128 falls in the last bucket); negative codes: 2^fw - entry."""
    nb = 128 >> drop
    b = np.arange(nb, dtype=np.float64)
    pos = np.floor((1 << fw) / (1.0 + np.exp(-((b * (1 << drop) + ((1 << drop) - 1) / 2.0) / 16.0))) + 0.5).astype(np.int64)
    x = np.arange(-128, 128)
    e = pos[np.minimum(np.abs(x) >> drop, nb - 1)]
    return np.where(x >= 0, e, (1 << fw) - e).astype(np.int64)


def sigma_for(K: Knobs) -> np.ndarray:
    if K.sw_sigma == "sym":
        return _sigma_table_sym(K.sw_frac_w, K.sw_sigma_drop)
    return _sigma_table(K.sw_frac_w, _ln_key(K))


def swiglu_silu(gate_i8: np.ndarray, K: Knobs = RECOMMENDED) -> np.ndarray:
    """The wide silu intermediate the hardware keeps in scratch_a: sat(round(x * sigma >> drop)) in K.sw_scratch_bits bits
    (FW_sw+4 fractional bits less the dropped ones). With sw_scratch_bits=12, FRAC_W=6 this is x*sigma rounded >>2."""
    fw = K.sw_frac_w
    x = np.asarray(gate_i8, dtype=np.int64)
    w = x * sigma_for(K)[x + 128]
    n = K.sw_scratch_bits
    if n is None or n >= 8 + fw:
        return w
    drop = 8 + fw - n
    lim = 1 << (n - 1)
    return np.clip((w + (1 << (drop - 1))) >> drop, -lim, lim - 1)


def swiglu_prod(gate_i8: np.ndarray, up_i8: np.ndarray, K: Knobs = RECOMMENDED) -> np.ndarray:
    """silu(gate)*up * 2^(frac_w+4), exact integer, with the silu intermediate optionally stored in K.sw_scratch_bits."""
    fw = K.sw_frac_w
    x = np.asarray(gate_i8, dtype=np.int64)
    g = np.asarray(up_i8, dtype=np.int64)
    silu_w = x * sigma_for(K)[x + 128]                    # silu(x) * 2^(fw+4), signed 8+fw bits
    n = K.sw_scratch_bits
    if n is not None and n < 8 + fw:
        drop = 8 + fw - n
        lim = 1 << (n - 1)
        silu_s = np.clip((silu_w + (1 << (drop - 1))) >> drop, -lim, lim - 1)
        return (silu_s * g) << drop
    return silu_w * g


def swiglu(gate_i8: np.ndarray, up_i8: np.ndarray, K: Knobs = RECOMMENDED, static_e: int = 0):
    """Returns (y_i8, e): real ffn_h = y_i8 * up_scale / 2^e. Output gain e per row (last axis):
      dynamic    : from the exact row max of |prod| (hardware: the group sequence run twice -- max pass, requant pass)
      bound      : from max|silu| * max|up| over the row (one pass if the row maxima are known up front)
      bound_xmax : like bound but max|silu| taken from the largest gate code only (silu is increasing above -1.28;
                   the negative side is bounded by ~0.29, the table's minimum is -0.287)
      online     : single chain pass; groups of 8 are written at the running gain and the int8 values already written are
                   right-shifted (rounded) whenever the running max forces a lower gain (see _online_row)
      static     : given (calibrated per layer);  none : 0."""
    prod = swiglu_prod(gate_i8, up_i8, K)
    fw = K.sw_frac_w
    total = fw + 4
    top = (1 << (K.sw_out_bits - 1)) - 1
    if K.sw_gain == "online":
        flat = prod.reshape(-1, prod.shape[-1])
        st = [None] * len(flat)
        if K.sw_online_start is not None:
            x = np.asarray(gate_i8, dtype=np.int64).reshape(flat.shape)
            sg = sigma_for(K)
            bnd = np.abs(x * sg[x + 128]).max(axis=-1) * np.maximum(np.abs(np.asarray(up_i8, dtype=np.int64).reshape(flat.shape)).max(axis=-1), 1)
            st = [int(np.clip(_gain(b, total) + K.sw_online_start, -8, 12)) for b in bnd]
        ys, es = zip(*[_online_row(r, total, st[i]) for i, r in enumerate(flat)])
        return (np.array(ys, dtype=np.int8).reshape(prod.shape),
                np.array(es, dtype=np.int64).reshape(prod.shape[:-1] + (1,)))
    if K.sw_gain == "dynamic":
        mx = np.maximum(np.max(np.abs(prod), axis=-1, keepdims=True), 1)
        e = np.clip(np.floor(np.log2(float(top) * (1 << total) / mx)).astype(np.int64), -8, K.sw_gain_max)
    elif K.sw_gain in ("bound", "bound_xmax"):
        x = np.asarray(gate_i8, dtype=np.int64)
        sig = sigma_for(K)
        if K.sw_gain == "bound":
            smax = np.max(np.abs(x * sig[x + 128]), axis=-1, keepdims=True)
        else:
            xm = np.max(x, axis=-1, keepdims=True)
            smax = np.maximum(np.abs(xm * sig[xm + 128]), int(0.29 * (1 << total)))
        gmax = np.maximum(np.max(np.abs(np.asarray(up_i8, dtype=np.int64)), axis=-1, keepdims=True), 1)
        bound = np.maximum(smax * gmax, 1)
        e = np.clip(np.floor(np.log2(127.0 * (1 << total) / bound)).astype(np.int64) + K.sw_gain_offset, -8, 12)
    elif K.sw_gain == "static":
        e = np.full(prod.shape[:-1] + (1,), int(static_e), dtype=np.int64)
    else:
        e = np.zeros(prod.shape[:-1] + (1,), dtype=np.int64)
    sh = total - e                                       # e > total (tiny rows) means a LEFT shift by -sh
    y = np.where(sh > 0, (prod + (1 << np.maximum(sh - 1, 0))) >> np.maximum(sh, 0), prod << np.maximum(-sh, 0))
    return np.clip(y, -top - 1, top).astype(np.int8 if top == 127 else np.int16), e


def _gain(mx, total):
    return int(np.clip(math.floor(math.log2(127.0 * (1 << total) / max(int(mx), 1))), -8, 12))


def _online_row(prod_row: np.ndarray, total: int, start=None):
    """One row, groups of 8 lanes in processing order. Returns (int8 row, final gain e)."""
    g = prod_row.reshape(-1, 8)
    e_run = np.minimum.accumulate(np.array([_gain(m, total) for m in np.maximum.accumulate(np.abs(g).max(axis=-1))]))
    if start is not None:
        e_run = np.minimum(e_run, start)
    sh = total - e_run[:, None]
    y = np.clip((g + (1 << (sh - 1))) >> sh, -128, 127)
    levels = np.unique(e_run)[::-1]
    for k in range(1, len(levels)):
        d = int(levels[k - 1] - levels[k])
        sel = e_run > levels[k]
        y[sel] = np.clip((y[sel] + (1 << (d - 1))) >> d, -128, 127)
    return y.reshape(-1).astype(np.int8), int(e_run[-1])


def static_gain(prod_row_max: float, total: int) -> int:
    """Per-layer static gain from the largest |prod| seen in calibration."""
    return int(np.clip(math.floor(math.log2(127.0 * (1 << total) / max(prod_row_max, 1.0))), -8, 12))


# ---------------------------------------------------------------- softmax / attention
@lru_cache(maxsize=None)
def _ln16(lnkey) -> np.ndarray:
    K = Knobs(ln_mode=lnkey[0], ln_segments=lnkey[1], ln_coef_bits=lnkey[2], ln_unified_bits=lnkey[3], ln_out_bits=lnkey[4], ln_zero_one=lnkey[5])
    return np.array([ln_unit(v, FW, K) if v > 0 else 0 for v in range(65536)], dtype=np.int64).clip(-128, 127)


def attention(q: np.ndarray, k: np.ndarray, v: np.ndarray, K: Knobs = RECOMMENDED, **kw) -> np.ndarray:
    """Causal GQA attention; the softmax runs on the shared N=8 tile with this config's ln (SM_P3)."""
    return attention_vpu(q, k, v, softmax="vpu", ln16=_ln16(_ln_key(K)), tile_skip=K.sm_tile_skip,
                         renormalize=K.sm_renorm, **kw)


def with_(K: Knobs, **kw) -> Knobs:
    return replace(K, **kw)
