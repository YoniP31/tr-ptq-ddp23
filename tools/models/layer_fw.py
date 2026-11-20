"""tools/models/layer_fw.py -- reference of one Llama decoder layer in the form the firmware runs it (docs/llama/ROADMAP.md, M5).

Dataflow: float32 residual stream on the CPU; int8 matmuls on the MAC array with exact int32 accumulators (raw mode), dequantized
on the CPU; the VPU runs RMSNorm, softmax tiles and SwiGLU. Every float operation is an IEEE float32 +, -, *, / or a conversion, in
a fixed order, so the RV32 soft-float firmware reproduces it bit for bit.

  rmsnorm      x_code = round(x / s), s = max|x| / 127  ->  VPU (tools/models/vpu_ops.py::rms_trace)  ->  y_code
               xn = (y_code * 1/16) * gamma
  linear       xs = max|xn| / 127; x8 = round(xn / xs); acc = W8 . x8 (int32); out = (acc * xs) * w_scale[row]
  rope         q' = q * cos + rot(q) * sin  (rot(q) = [-q2, q1] on the two halves)
  attention    q, k, v quantized per head with STATIC scales (calibration); scores on the MAC array; codes, VPU softmax tiles,
               integer log-sum-exp, P.V (tools/models/attn_int.py); o = y * (v_scale / 255)
  swiglu       gate_i8 = round(gate * 16), up_i8 = round(up / s_up), s_up = max|up| / 127; VPU two-pass; ffn_h = y * s_up * 2^-e
  residuals    float32 adds

round(.) is round half away from zero, computed as trunc(q + 0.5) for q >= 0 and trunc(q - 0.5) otherwise (float32 arithmetic).
"""
import math
import os
import sys
from dataclasses import dataclass, field

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import models.vpu_ops as O  # noqa: E402
import models.vpu_softmax_attn as VA  # noqa: E402
from models import attn_int as A  # noqa: E402

f32 = np.float32
HALF = f32(0.5)
SIXTEENTH = f32(0.0625)


def round_away(q: np.ndarray) -> np.ndarray:
    """float32 -> int64, half away from zero (the firmware's (int)(q >= 0 ? q + 0.5f : q - 0.5f))."""
    q = np.asarray(q, dtype=f32)
    return np.trunc(np.where(q >= 0, q + HALF, q - HALF)).astype(np.int64)


def quant_dyn(v: np.ndarray):
    """Per-vector dynamic int8 quantization. Returns (int8 codes, float32 scale)."""
    v = np.asarray(v, dtype=f32)
    m = np.max(np.abs(v))
    s = (m / f32(127.0)).astype(f32) if m > 0 else f32(1.0)
    return np.clip(round_away(v / s), -128, 127).astype(np.int8), s


@dataclass
class Cfg:
    hidden: int
    H: int
    Hkv: int
    D: int
    ffn: int


@dataclass
class Weights:
    ln1: np.ndarray; ln2: np.ndarray                      # float32 (hidden,)
    Wq: np.ndarray; Wk: np.ndarray; Wv: np.ndarray; Wo: np.ndarray    # int8 (out, in)
    Wg: np.ndarray; Wu: np.ndarray; Wd: np.ndarray
    sq_: np.ndarray; sk_: np.ndarray; sv_: np.ndarray; so_: np.ndarray; sg_: np.ndarray; su_: np.ndarray; sd_: np.ndarray  # float32 row scales
    cos: np.ndarray; sin: np.ndarray                      # float32 (maxpos, D)
    q_scale: np.ndarray; k_scale: np.ndarray; v_scale: np.ndarray    # float32 static per-head scales (H,), (Hkv,), (Hkv,)


@dataclass
class State:
    K: np.ndarray; V: np.ndarray                          # int8 (maxpos, Hkv, D)


def new_state(cfg: Cfg, maxpos: int) -> State:
    return State(np.zeros((maxpos, cfg.Hkv, cfg.D), np.int8), np.zeros((maxpos, cfg.Hkv, cfg.D), np.int8))


def score_mults(cfg: Cfg, w: Weights) -> np.ndarray:
    g = cfg.H // cfg.Hkv
    return np.array([round(float(w.q_scale[h]) * float(w.k_scale[h // g]) / math.sqrt(cfg.D) * 16 * (1 << 20)) for h in range(cfg.H)], dtype=np.int64)


def rms_hw(x: np.ndarray, gamma: np.ndarray, K=O.RECOMMENDED) -> np.ndarray:
    """VPU RMSNorm of one row (float32 in/out); the row length is a multiple of 8 (non-powers of two: corrected by O.rms_corr, last, as in tr_llama.c)."""
    xc, _ = quant_dyn(x)
    inv = O.rms_trace(xc.astype(np.int64), K)["inv"]
    sh = O.FW + K.rms_inv_bits + 4 - K.rms_out_frac
    lim = 1 << (K.rms_out_bits - 1)
    y = np.clip((xc.astype(np.int64) * inv + ((1 << (sh - 1)) if K.rms_round else 0)) >> sh, -lim, lim - 1)
    return ((y.astype(f32) * f32(1.0 / (1 << K.rms_out_frac))) * gamma) * O.rms_corr(x.shape[-1])


def rms_exact(x: np.ndarray, gamma: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float64)
    return ((x / np.sqrt(np.mean(x ** 2) + 1e-5)) * gamma).astype(f32)


def linear(xn: np.ndarray, W: np.ndarray, ws: np.ndarray) -> np.ndarray:
    x8, xs = quant_dyn(xn)
    acc = (W.astype(np.int64) @ x8.astype(np.int64)).astype(np.int32)     # exact: |acc| < 2^31
    return (acc.astype(f32) * xs) * ws


def rope(x: np.ndarray, cos: np.ndarray, sin: np.ndarray) -> np.ndarray:
    """x: (heads, D) float32, cos/sin: (D,)."""
    d = x.shape[-1] // 2
    rot = np.concatenate([-x[..., d:], x[..., :d]], axis=-1)
    return (x * cos) + (rot * sin)


def step(cfg: Cfg, w: Weights, x: np.ndarray, pos: int, st: State, tile, K=O.RECOMMENDED, dbg=None, exact_norm=False) -> np.ndarray:
    """One token (float32 (hidden,)) at position pos; updates the KV cache; returns the new residual.
    exact_norm: use an exact float RMSNorm instead of the VPU for this token (reference only; the firmware uses precomputed KV
    entries for the context-free BOS token, whose outlier activations the VPU RMSNorm does not handle, see llama32_1b.EXACT_TOKEN_IDS)."""
    H, Hkv, D, g = cfg.H, cfg.Hkv, cfg.D, cfg.H // cfg.Hkv
    xn = rms_exact(x, w.ln1) if exact_norm else rms_hw(x, w.ln1, K)
    q = linear(xn, w.Wq, w.sq_).reshape(H, D)
    k = linear(xn, w.Wk, w.sk_).reshape(Hkv, D)
    v = linear(xn, w.Wv, w.sv_).reshape(Hkv, D)
    q = rope(q, w.cos[pos], w.sin[pos]); k = rope(k, w.cos[pos], w.sin[pos])
    q8 = np.clip(round_away(q / w.q_scale[:, None]), -128, 127).astype(np.int8)
    st.K[pos] = np.clip(round_away(k / w.k_scale[:, None]), -128, 127).astype(np.int8)
    st.V[pos] = np.clip(round_away(v / w.v_scale[:, None]), -128, 127).astype(np.int8)
    n = pos + 1
    smult = score_mults(cfg, w)
    attn = np.zeros((H, D), dtype=f32)
    valid = np.ones(n, dtype=bool)
    for h in range(H):
        kv = h // g
        acc = (st.K[:n, kv, :].astype(np.int64) @ q8[h].astype(np.int64))
        y = A.row_int(A.codes(acc, valid, int(smult[h])), valid, st.V[:n, kv, :].astype(np.int64), tile)
        attn[h] = y.astype(np.int32).astype(f32) * (w.v_scale[kv] / f32(255.0))
    o = linear(attn.reshape(-1), w.Wo, w.so_)
    x1 = x + o
    xn2 = rms_exact(x1, w.ln2) if exact_norm else rms_hw(x1, w.ln2, K)
    gate = linear(xn2, w.Wg, w.sg_)
    up = linear(xn2, w.Wu, w.su_)
    g8 = np.clip(round_away(gate * f32(16.0)), -128, 127).astype(np.int8)
    u8, us = quant_dyn(up)
    y8, e = O.swiglu(g8, u8, K)
    e = int(np.asarray(e).reshape(-1)[0])
    ffn_h = (y8.astype(f32) * us) * f32(2.0 ** -e)
    x2 = x1 + linear(ffn_h, w.Wd, w.sd_)
    if dbg is not None:
        dbg.update(xn=xn, q=q, k=k, v=v, attn=attn, o=o, x1=x1, xn2=xn2, gate=gate, up=up, ffn_h=ffn_h, e=e)
    return x2


def load_bos(st: State, bos_k: np.ndarray, bos_v: np.ndarray) -> None:
    """Position 0 of every prompt is BOS: its K/V are context-free and come precomputed (calibrate_fw.py), not from the VPU."""
    st.K[0], st.V[0] = bos_k, bos_v
