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
    # ---- SwiGLU ----
    sw_frac_w: int = 6                   # fractional bits of the sigmoid chain (alpha / exp / ln)
    sw_scratch_bits: Optional[int] = None  # None: silu product kept wide; n: stored in n signed bits between passes
    sw_gain: str = "dynamic"             # 'none' | 'static' | 'dynamic' (exact row max of |prod|, needs 2 passes) |
                                         # 'bound' (max|silu| * max|up| over the row) | 'bound_xmax' (silu at the largest gate code)
    sw_gain_max: int = 12                # upper clip of the row gain exponent e. RECOMMENDED/FALLBACK use 10 (= FRAC_W+4: shift >= 0, no left shift in hardware; real rows have e in [-3, 2])
    sw_gain_offset: int = 0              # added to the gain exponent for 'bound*' modes (>0 accepts rare saturation)
    sw_online_start: Optional[int] = None  # 'online' mode: None = start at the maximum gain, else bound gain + this
    # ---- softmax tile / attention ----
    sm_renorm: bool = False
    sm_tile_skip: bool = True


# Best accuracy under the shared-datapath constraint: ONE ln unit (B=6) for all three operators, all must-haves on.
RECOMMENDED = Knobs(ln_mode="pwl", ln_segments=2, ln_coef_bits=8, ln_unified_bits=6,
                    rms_k=2, rms_inv_bits=4, rms_inv_cap=4095, rms_dynamic_shift=False, rms_round=True,
                    sw_frac_w=6, sw_scratch_bits=12, sw_gain="dynamic", sw_gain_max=10, sm_renorm=False, sm_tile_skip=True)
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
def rms_trace(x_code: np.ndarray, K: Knobs = RECOMMENDED) -> dict:
    """The scalar part of RMSNorm for one int8 code vector (= what the tiled hardware flow computes once per row):
    S (sum of squares, accumulated across tiles), mk (rounded mean at FW+k fractional bits, W_MAC-saturated), log_s
    (ln at Q4.4), half (-0.5 ln, rounded), growth (sign-guard flip), ew (exp result at 8 fractional bits) and inv (wide
    inv_rms, the register the apply tiles multiply by)."""
    n = x_code.shape[0]
    log2n = int(round(math.log2(n)))
    k = K.rms_k
    S = int(np.sum(x_code.astype(np.int64) ** 2))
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
    """RMSNorm over one token vector (power-of-2 length). Returns float rmsnorm(x)*gamma; the output of the hardware
    is the int8 code y_code at per-token scale (returned already multiplied by that scale)."""
    in_scale = np.max(np.abs(x_real)) / 127.0
    x_code = np.clip(np.round(x_real / in_scale), -128, 127).astype(np.int64)
    inv = rms_trace(x_code, K)["inv"]
    b = K.rms_inv_bits
    if K.rms_dynamic_shift:
        sh = max(1, int(inv).bit_length())
        y = np.clip((x_code * inv + (1 << (sh - 1))) >> sh, -128, 127)
        return y.astype(np.float64) * (2.0 ** sh / (256.0 * (1 << b))) * gamma
    sh = FW + b
    y = np.clip((x_code * inv + ((1 << (sh - 1)) if K.rms_round else 0)) >> sh, -128, 127)
    return y.astype(np.float64) / (1 << FW) * gamma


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


def swiglu_silu(gate_i8: np.ndarray, K: Knobs = RECOMMENDED) -> np.ndarray:
    """The wide silu intermediate the hardware keeps in scratch_a: sat(round(x * sigma >> drop)) in K.sw_scratch_bits bits
    (FW_sw+4 fractional bits less the dropped ones). With sw_scratch_bits=12, FRAC_W=6 this is x*sigma rounded >>2."""
    fw = K.sw_frac_w
    x = np.asarray(gate_i8, dtype=np.int64)
    w = x * _sigma_table(fw, _ln_key(K))[x + 128]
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
    silu_w = x * _sigma_table(fw, _ln_key(K))[x + 128]                    # silu(x) * 2^(fw+4), signed 8+fw bits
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
    if K.sw_gain == "online":
        flat = prod.reshape(-1, prod.shape[-1])
        st = [None] * len(flat)
        if K.sw_online_start is not None:
            x = np.asarray(gate_i8, dtype=np.int64).reshape(flat.shape)
            sg = _sigma_table(fw, _ln_key(K))
            bnd = np.abs(x * sg[x + 128]).max(axis=-1) * np.maximum(np.abs(np.asarray(up_i8, dtype=np.int64).reshape(flat.shape)).max(axis=-1), 1)
            st = [int(np.clip(_gain(b, total) + K.sw_online_start, -8, 12)) for b in bnd]
        ys, es = zip(*[_online_row(r, total, st[i]) for i, r in enumerate(flat)])
        return (np.array(ys, dtype=np.int8).reshape(prod.shape),
                np.array(es, dtype=np.int64).reshape(prod.shape[:-1] + (1,)))
    if K.sw_gain == "dynamic":
        mx = np.maximum(np.max(np.abs(prod), axis=-1, keepdims=True), 1)
        e = np.clip(np.floor(np.log2(127.0 * (1 << total) / mx)).astype(np.int64), -8, K.sw_gain_max)
    elif K.sw_gain in ("bound", "bound_xmax"):
        x = np.asarray(gate_i8, dtype=np.int64)
        sig = _sigma_table(fw, _ln_key(K))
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
    return np.clip(y, -128, 127).astype(np.int8), e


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
