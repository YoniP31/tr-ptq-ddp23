"""tools/models/attn_int.py -- integer reference of the CPU side of the Llama flash-attention (docs/llama/ROADMAP.md, item 2).

The VPU computes, per 8-key tile, the Q0.8 probabilities and z = sat8(max + ln S) (tr_softmax_tile). Everything around the tile
is integer arithmetic on the CPU and is specified here bit by bit; the C firmware (tr_attn_*) implements the same functions:

  1. scores:   acc[j] = Q . K[j]            (int32)
  2. codes:    code[j] = clip((acc[j] - rowmax) * mult + 2^19 >> 20, -128, 127)   Q4.4, mult per head (round(scale*16*2^20))
  3. tiles:    8 consecutive codes, padded with -128; the VPU gives p[8] (Q0.8) and z (Q4.4)
  4. skip:     a tile with no live key (all valid codes at -128) is skipped
  5. combine:  zmax = max z; w[t] = EXP16[zmax - z[t]]; S = sum w; lse = zmax + ln(S / 2^16) (Q4.4);
               resc[t] = EXP16[lse - z[t]]                                    (Q0.16, <= 1)
  6. PV:       a[t][d] = sum_i p[t][i] * V[key][d]  (int32); y[d] = sum_t a[t][d] * resc[t] + 2^15 >> 16   (int32)
  7. output:   o[d] = y[d] * sv / 255 (float reference), or out = sat8((y * mult_o + 2^(s-1)) >> s) in firmware

Tables: EXP16[d] = round(65536 * exp(-d/16)), d = 0..255; LNM12[k] = round(4096 * ln(1 + (k + 0.5)/64)), k = 0..63; ln2 = 2839/4096.
"""
import math

import numpy as np

EXP16 = np.array([round(65536 * math.exp(-d / 16)) for d in range(256)], dtype=np.int64)
LNM12 = np.array([round(4096 * math.log(1 + (k + 0.5) / 64)) for k in range(64)], dtype=np.int64)
LN2_12 = 2839


def ln_q12(s: int) -> int:
    """ln(s / 2^16) in Q12 (1/4096 nat), s >= 1; 64-entry mantissa table, mid-bucket (max error 0.008 nat)."""
    L = int(s).bit_length() - 1
    m = (s >> (L - 6)) & 63 if L >= 6 else (s << (6 - L)) & 63
    return (L - 16) * LN2_12 + int(LNM12[m])


def combine(z: np.ndarray, live: np.ndarray):
    """z: int8 (T,) tile offsets, live: bool (T,), at least one live. Returns (lse Q4.4 int, resc int64 (T,) Q0.16; 0 for dead tiles)."""
    zl = z.astype(np.int64)
    zmax = int(zl[live].max())
    S = int(EXP16[np.clip(zmax - zl, 0, 255)][live].sum())
    lse = zmax + ((ln_q12(S) + 128) >> 8)                    # Q12 -> Q4.4, rounded
    resc = np.where(live, EXP16[np.clip(lse - zl, 0, 255)], 0)
    return lse, resc


def codes(acc: np.ndarray, valid: np.ndarray, mult: int) -> np.ndarray:
    """acc: int64 (S,) scores of one query row, valid: bool (S,). Returns int8 Q4.4 codes (invalid -> -128)."""
    diff = np.where(valid, acc - acc[valid].max(), 0)
    c = np.clip((diff * mult + (1 << 19)) >> 20, -128, 127)
    return np.where(valid, c, -128).astype(np.int8)


def row_int(code: np.ndarray, valid: np.ndarray, Vq: np.ndarray, vpu_tile):
    """One query row. code: int8 (S,), valid: bool (S,), Vq: int (S,D) values of this kv head, vpu_tile(x8) -> (p uint8[8], z int8).
    Returns y: int64 (D,) (sum over tiles of p.V * resc, rounded >> 16), i.e. the row output times 255 in V units."""
    S, D = Vq.shape
    T = (S + 7) // 8
    c = np.full(T * 8, -128, dtype=np.int8); c[:S] = code
    v = np.zeros(T * 8, dtype=bool); v[:S] = valid
    ps, zs, live = [], [], np.zeros(T, dtype=bool)
    for t in range(T):
        p, z = vpu_tile(c[t * 8:t * 8 + 8])
        ps.append(p); zs.append(z)
        vt = v[t * 8:t * 8 + 8]
        live[t] = vt.any() and not np.all(c[t * 8:t * 8 + 8][vt] == -128)
    lse, resc = combine(np.array(zs, dtype=np.int8), live)
    acc = np.zeros(D, dtype=np.int64)
    Vp = np.zeros((T * 8, D), dtype=np.int64); Vp[:S] = Vq
    for t in range(T):
        if not live[t]:
            continue
        pt = np.where(v[t * 8:t * 8 + 8], ps[t].astype(np.int64), 0)
        acc += (pt @ Vp[t * 8:t * 8 + 8]) * int(resc[t])
    return (acc + (1 << 15)) >> 16


def attention_int(Qq, Kq, Vq, score_mult, out_mult, out_shift, pos0, vpu_tile):
    """Multi-head GQA causal attention for nq query rows, all integer (what firmware tr_attention does).
    Qq: int (nq,H,D) rows at positions pos0..pos0+nq-1; Kq, Vq: int (S,Hkv,D) caches (S >= pos0+nq);
    score_mult: (H,) per-head multiplier of the score requantizer (round(scale_q*scale_k/sqrt(D)*16*2^20));
    out_mult: (H,D) per-channel multiplier and out_shift: output requantizer, out = sat8((y*out_mult + 2^(s-1)) >> s).
    Returns int8 (nq,H,D)."""
    nq, H, D = Qq.shape
    g = H // Kq.shape[1]
    out = np.zeros((nq, H, D), dtype=np.int8)
    for i in range(nq):
        n = pos0 + i + 1
        valid = np.ones(n, dtype=bool)
        for h in range(H):
            kv = h // g
            acc = (Kq[:n, kv, :].astype(np.int64) @ Qq[i, h, :].astype(np.int64))
            y = row_int(codes(acc, valid, int(score_mult[h])), valid, Vq[:n, kv, :], vpu_tile)
            out[i, h] = np.clip((y * out_mult[h].astype(np.int64) + (1 << (out_shift - 1))) >> out_shift, -128, 127)
    return out
