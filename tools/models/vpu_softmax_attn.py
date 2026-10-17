"""tools/models/vpu_softmax_attn.py -- causal GQA attention whose softmax runs on the
VPU's fixed N=8 softmax primitive (SM_P1..SM_P4, tr_math_model.hpp softmax_hw_model_ex),
orchestrated by a CPU as a flash-style tiled/online softmax.

Division of labour modelled here (docs/llama/overview.md):
  hardware (bit-exact):  per 8-key tile: max, sum exp(x-max), ln(S), probs Q0.8 uint8, and z = max+ln(S) (int8, Q4.4)
  CPU / controller:      QK^T accumulate (int32), row-max subtraction, requantize scores to Q4.4 int8,
                         cross-tile logsumexp of the tile z values, tile rescale, P.V accumulate.
"""
import math
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import tr_vpu_model as _vpu  # noqa: E402

_ANCH = _vpu.exp_anchor_table(8, 8)
# tr_exp_alu_product_raw(d) for every int8 d, and tr_new_ln_scalar(slice16, 4) for every 16-bit slice.
_RAW = np.array([_vpu.exp_eval_raw(d, 4, _ANCH, 8, 3) for d in range(-128, 128)], dtype=np.int64)
_LN16 = np.array([_vpu.ln_eval(v, 4, 8) for v in range(65536)], dtype=np.int64)


def make_ln16(ln_fn) -> np.ndarray:
    """SM_P3's ln table (slice16 -> ln, bits=4, int8-saturated) for a candidate ln_eval implementation."""
    return np.array([ln_fn(v, 4, 8) for v in range(65536)], dtype=np.int64)


def softmax_hw_ex_vec(x_i8: np.ndarray, ln16: np.ndarray = None):
    """Vectorized, bit-exact replica of softmax_hw_model_ex over the last axis (size 8).
    x_i8: (..., 8) int8 (Q4.4). Returns (probs uint8 (...,8) Q0.8, z int8 (...) = max+ln(S)).
    ln16: SM_P3 ln table. The default (ln_eval at BITS=4) is NOT the shipped unit (shared ln at BITS=6): pass
    models.vpu_ops._ln16(_ln_key(K)) (golden file key 'ln16') to match the RTL."""
    x = np.asarray(x_i8, dtype=np.int64)
    assert x.shape[-1] == 8
    mx = x.max(axis=-1, keepdims=True)
    d = np.clip(x - mx, -128, 127)
    S = _RAW[d + 128].sum(axis=-1)
    ln_s = np.clip((_LN16 if ln16 is None else ln16)[(S >> 8) & 0xFFFF], -128, 127)
    sub = np.clip(mx[..., 0] + ln_s, -128, 127)
    d2 = np.clip(x - sub[..., None], -128, 127)
    out = np.minimum(_RAW[d2 + 128] >> 4, 255).astype(np.uint8)
    return out, sub.astype(np.int8)


def attention_exact_fast(Q: np.ndarray, K: np.ndarray, V: np.ndarray) -> np.ndarray:
    """Vectorized exact float causal GQA attention. Q:(S,H,D) K,V:(S,Hkv,D) -> (S,H,D).
    Same math as llama32_1b.causal_attention_exact (kv_head = h // group)."""
    S, H, D = Q.shape
    g = H // K.shape[1]
    Kr, Vr = np.repeat(K, g, axis=1), np.repeat(V, g, axis=1)
    sc = np.einsum("qhd,khd->hqk", Q, Kr) / math.sqrt(D)
    sc = np.where(np.tril(np.ones((S, S), dtype=bool))[None], sc, -np.inf)
    sc = sc - sc.max(axis=-1, keepdims=True)
    p = np.exp(sc)
    p /= p.sum(axis=-1, keepdims=True)
    return np.einsum("hqk,khd->qhd", p, Vr)


def _quant_head(x: np.ndarray, scale=None):
    """Per-head symmetric int8. x:(S,Hx,D). scale: None -> dynamic max over the sequence, else (Hx,) array."""
    if scale is None:
        scale = np.max(np.abs(x), axis=(0, 2)) / 127.0
    scale = np.maximum(np.asarray(scale, dtype=np.float64), 1e-12)
    q = np.clip(np.round(x / scale[None, :, None]), -128, 127).astype(np.int64)
    return q, scale


def attention_vpu(Q: np.ndarray, K: np.ndarray, V: np.ndarray, qkv_quant=True, score_quant=True,
                  softmax="vpu", tile_skip=True, renormalize=False, static_scales=None, return_probs=False,
                  ln16=None):
    """Causal GQA attention with the softmax on the VPU's N=8 primitive; every stage is switchable
    so each approximation can be ablated against exact float (docs/llama/overview.md).

    qkv_quant   : per-head int8 Q/K/V (scores then accumulate exactly in int; static_scales=(sq,sk,sv) arrays
                  of per-head scales, else dynamic max over the sequence).
    score_quant : CPU requantizes (acc - rowmax) to a Q4.4 int8 code (code/16 = nats), clipped to [-128, 0].
    softmax     : 'exact' (float, on the dequantized codes) or 'vpu' (8-key tiles through softmax_hw_ex_vec).
    tile_skip   : skip tiles whose valid keys are ALL clipped at -128 (>=8 nats below the row max; otherwise they
                  would each contribute exp(-8) instead of ~0).
    renormalize : divide the combined probabilities by their sum (a controller-side division).
    Returns (S,H,D) float64 [, probs (H,S,S)]."""
    S, H, D = Q.shape
    Hkv = K.shape[1]
    g = H // Hkv
    if qkv_quant:
        sq_, sk_, sv_ = (None, None, None) if static_scales is None else static_scales
        Qq, sq = _quant_head(Q, sq_); Kq, sk = _quant_head(K, sk_); Vq, sv = _quant_head(V, sv_)
        Kr, Vr = np.repeat(Kq, g, axis=1), np.repeat(Vq, g, axis=1)
        acc = np.einsum("qhd,khd->hqk", Qq, Kr).astype(np.int64)
        scale_s = (sq * np.repeat(sk, g)) / math.sqrt(D)             # real nats per accumulator unit, (H,)
        Vdeq = Vr.astype(np.float64) * np.repeat(sv, g)[None, :, None]
    else:
        Kr, Vr = np.repeat(K, g, axis=1), np.repeat(V, g, axis=1)
        acc = np.einsum("qhd,khd->hqk", Q, Kr)
        scale_s = np.full(H, 1.0 / math.sqrt(D))
        Vdeq = Vr
    valid = np.tril(np.ones((S, S), dtype=bool))[None]                # (1,S,S)
    big = np.iinfo(np.int64).min // 4 if qkv_quant else -np.inf
    macc = np.where(valid, acc, big).max(axis=-1, keepdims=True)
    diff = acc - macc                                                 # <= 0 on valid keys

    if score_quant:
        # CPU requantizer: code = clip(round(diff * scale_s * 16), -128, 0) with a (mult, shift=20) pair per head
        mult = np.round(scale_s * 16.0 * (1 << 20)).astype(np.int64)
        d64 = np.where(valid, diff, 0).astype(np.int64)
        code = np.clip((d64 * mult[:, None, None] + (1 << 19)) >> 20, -128, 127)
        xr = code.astype(np.float64) / 16.0
    else:
        code = None
        xr = diff * scale_s[:, None, None]

    if softmax == "exact":
        e = np.where(valid, np.exp(np.where(valid, xr, 0.0)), 0.0)
        p = e / e.sum(axis=-1, keepdims=True)
    else:
        assert score_quant, "the VPU softmax consumes a Q4.4 int8 code"
        T = (S + 7) // 8
        pad = T * 8 - S
        c = np.pad(np.where(valid, code, -128), ((0, 0), (0, 0), (0, pad)), constant_values=-128).astype(np.int8)
        vmask = np.pad(np.broadcast_to(valid, (H, S, S)), ((0, 0), (0, 0), (0, pad)), constant_values=False)
        ct = c.reshape(H, S, T, 8)
        out, z = softmax_hw_ex_vec(ct, ln16)                          # (H,S,T,8) uint8, (H,S,T) int8
        vt = vmask.reshape(H, S, T, 8)
        live = vt.any(axis=-1)
        if tile_skip:
            live &= ~(np.where(vt, ct == -128, True).all(axis=-1))   # every valid key clipped at the floor
        zr = z.astype(np.float64) / 16.0
        zm = np.where(live, zr, -np.inf)
        Z = zm.max(axis=-1, keepdims=True)
        Z = Z + np.log(np.exp(zm - Z).sum(axis=-1, keepdims=True))   # logsumexp over live tiles
        resc = np.where(live, np.exp(zr - Z), 0.0)                    # (H,S,T)
        pt = out.astype(np.float64) / 255.0 * resc[..., None]
        pt = np.where(vt & live[..., None], pt, 0.0)
        p = pt.reshape(H, S, T * 8)[:, :, :S]
        if renormalize:
            p = p / np.maximum(p.sum(axis=-1, keepdims=True), 1e-12)
    o = np.einsum("hqk,khd->qhd", p, Vdeq)
    return (o, p) if return_probs else o
