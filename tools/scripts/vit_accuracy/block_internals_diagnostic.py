#!/usr/bin/env python3
"""
tools/scripts/vit_accuracy/block_internals_diagnostic.py — stage-by-stage
float-vs-int8 correlation INSIDE one encoder block.

layer_diagnostic.py showed block 0's output already isn't perfect (all-token
mean correlation ~0.8) and block 1 collapses it further, uniformly across
every token (~0.3), not just via attention pulling in already-bad neighbors.
This script re-implements ONE block (default: layer 1) stage by stage for
both the float reference and the int8 model side by side, on the SAME
already-computed block-0 output, and reports all-token correlation at each
internal checkpoint -- to find which specific operation inside the block
(LayerNorm, Q/K/V projection, attention/softmax, O-proj, FFN gate/GELU,
FFN down) is where the damage actually happens.

Usage:
  python3 tools/scripts/vit_accuracy/block_internals_diagnostic.py --n 5 --layer 1
"""
import argparse, csv, os, sys
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import (VitTinyWeights, VitTinyScales, VIT_TINY_CFG,
                             preprocess, extract_patches, patch_input_scale,
                             _float_block, _vit_block_int8, _layernorm_vec,
                             _add_bias_int8, _layernorm_int8, _float_softmax,
                             _float_gelu)
from infra.quant import quant as _quant, matmul_q, saturating_add
from infra.tr_math_hw import gelu_hw
from models.flash_attn import FlashAttnCfg, flash_attn_query
from scales import SCALES, OP_SCALES, LN_SCALES
from _common import _load_weights, _load_float_weights, _scales_from_table  # noqa: E402

W_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny")
IMG_DIR = os.path.join(W_DIR, "accuracy_images")


def _corr(a, b):
    a = a.astype(np.float64).ravel()
    b = b.astype(np.float64).ravel()
    if a.std() == 0 or b.std() == 0:
        return float('nan')
    return float(np.corrcoef(a, b)[0, 1])


def _all_tok_corr(x_f, x_i8):
    n = x_f.shape[0]
    cs = np.array([_corr(x_f[s], x_i8[s]) for s in range(n)])
    cs = cs[~np.isnan(cs)]
    return (float('nan'), float('nan'), float('nan')) if len(cs) == 0 else \
           (float(cs.min()), float(cs.mean()), float(cs.max()))


def _report(label, x_f, x_i8):
    lo, mean, hi = _all_tok_corr(x_f, x_i8)
    print(f"    {label:22s} min={lo:+.2f} mean={mean:+.2f} max={hi:+.2f}")


def _int8_forward_start(img, w8, sc, scale_x):
    patches = extract_patches(preprocess(img), VIT_TINY_CFG)
    patch_i8 = np.clip(np.round(patches / scale_x), -127, 127).astype(np.int8)
    acc = patch_i8.astype(np.int32) @ w8.W_patch.T.astype(np.int32)
    x_p = _quant(acc, sc.patch_mult, sc.patch_shift)
    x_p = _add_bias_int8(x_p, w8.b_patch, sc.patch_scale)
    return saturating_add(np.vstack([w8.cls_token.astype(np.int8)[None], x_p]), w8.pos_embed.astype(np.int8))


def _float_forward_start(img, wf, cfg):
    patches = extract_patches(preprocess(img), cfg)
    x_p = patches @ wf.W_patch.T + wf.b_patch
    return np.vstack([wf.cls_token[None], x_p]) + wf.pos_embed


def block_internals(x_i8, x_f, w8, wf, sc, cfg, i):
    """Manually mirrors _vit_block_int8()/_float_block() for layer `i`, side
    by side, reporting all-token correlation at each internal checkpoint."""
    seq_len = cfg.seq_len

    # Pre-attention LayerNorm
    X_norm_i8 = np.stack([_layernorm_int8(x_i8[s], w8.norm1_weight[i], w8.norm1_bias[i], sc.ln1_scale[i])
                          for s in range(seq_len)])
    X_norm_f = np.stack([_layernorm_vec(x_f[s], wf.norm1_weight[i], wf.norm1_bias[i])
                         for s in range(seq_len)])
    _report("X_norm (pre-attn LN)", X_norm_f, X_norm_i8)

    # Q/K/V projections
    Q_i8 = _add_bias_int8(np.stack([matmul_q(w8.W_Q[i], X_norm_i8[s], sc.proj_mult[i], sc.proj_shift[i])
                                    for s in range(seq_len)]), w8.b_Q[i], sc.proj_scale[i])
    K_i8 = _add_bias_int8(np.stack([matmul_q(w8.W_K[i], X_norm_i8[s], sc.proj_mult[i], sc.proj_shift[i])
                                    for s in range(seq_len)]), w8.b_K[i], sc.proj_scale[i])
    V_i8 = _add_bias_int8(np.stack([matmul_q(w8.W_V[i], X_norm_i8[s], sc.proj_mult[i], sc.proj_shift[i])
                                    for s in range(seq_len)]), w8.b_V[i], sc.proj_scale[i])
    Q_f = X_norm_f @ wf.W_Q[i].T + wf.b_Q[i]
    K_f = X_norm_f @ wf.W_K[i].T + wf.b_K[i]
    V_f = X_norm_f @ wf.W_V[i].T + wf.b_V[i]
    _report("Q (post Q-proj)", Q_f, Q_i8)
    _report("K (post K-proj)", K_f, K_i8)
    _report("V (post V-proj)", V_f, V_i8)

    # Attention
    fa_cfg = FlashAttnCfg(seq_len=seq_len, head_dim=cfg.head_dim,
                          score_mult=sc.score_mult[i], score_shift=sc.score_shift[i],
                          attn_mult=sc.attn_mult[i], attn_shift=sc.attn_shift[i])
    head_out_i8 = np.zeros_like(x_i8)
    head_out_f = np.zeros_like(x_f)
    for h in range(cfg.n_heads):
        hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
        K_h, V_h_T = K_i8[:, hb:he].copy(), V_i8[:, hb:he].T.copy()
        for s in range(seq_len):
            head_out_i8[s, hb:he] = flash_attn_query(Q_i8[s, hb:he], K_h, V_h_T, fa_cfg)
        scale = 1.0 / np.sqrt(cfg.head_dim)
        scores = Q_f[:, hb:he] @ K_f[:, hb:he].T * scale
        attn = _float_softmax(scores, axis=-1)
        head_out_f[:, hb:he] = attn @ V_f[:, hb:he]
    _report("head_out (post attn)", head_out_f, head_out_i8)

    # O-proj + residual
    proj_i8 = _add_bias_int8(np.stack([matmul_q(w8.W_O[i], head_out_i8[s], sc.oproj_mult[i], sc.oproj_shift[i])
                                       for s in range(seq_len)]), w8.b_O[i], sc.oproj_scale[i])
    proj_f = head_out_f @ wf.W_O[i].T + wf.b_O[i]
    _report("oproj_out (pre-res)", proj_f, proj_i8)
    x_i8_2 = saturating_add(x_i8, proj_i8)
    x_f_2 = x_f + proj_f
    _report("x (post O-proj+res)", x_f_2, x_i8_2)

    # Pre-FFN LayerNorm
    X_norm2_i8 = np.stack([_layernorm_int8(x_i8_2[s], w8.norm2_weight[i], w8.norm2_bias[i], sc.ln2_scale[i])
                           for s in range(seq_len)])
    X_norm2_f = np.stack([_layernorm_vec(x_f_2[s], wf.norm2_weight[i], wf.norm2_bias[i])
                          for s in range(seq_len)])
    _report("xn_pre_ffn (LN2)", X_norm2_f, X_norm2_i8)

    # FFN gate + GELU
    pre_gelu_i8 = _add_bias_int8(np.stack([_quant(w8.W_gate[i].astype(np.int32) @ X_norm2_i8[s].astype(np.int32),
                                                   sc.ffn_gate_mult[i], sc.ffn_gate_shift[i])
                                           for s in range(seq_len)]), w8.b_gate[i], sc.fc1_scale[i])
    ffn_h_i8 = gelu_hw(pre_gelu_i8)
    pre_gelu_f = X_norm2_f @ wf.W_gate[i].T + wf.b_gate[i]
    ffn_h_f = _float_gelu(pre_gelu_f)
    _report("ffn_h (post GELU)", ffn_h_f, ffn_h_i8)

    # FFN down + residual
    ffn_out_i8 = _add_bias_int8(np.stack([matmul_q(w8.W_down[i], ffn_h_i8[s], sc.ffn_down_mult[i], sc.ffn_down_shift[i])
                                          for s in range(seq_len)]), w8.b_down[i], sc.fc2_scale[i])
    ffn_out_f = ffn_h_f @ wf.W_down[i].T + wf.b_down[i]
    _report("ffn_out (pre-res)", ffn_out_f, ffn_out_i8)
    x_out_i8 = saturating_add(x_i8_2, ffn_out_i8)
    x_out_f = x_f_2 + ffn_out_f
    _report("x_out (post block)", x_out_f, x_out_i8)

    return x_out_i8, x_out_f


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--layer", type=int, default=1, help="which block to instrument internally")
    args = ap.parse_args()

    w8 = _load_weights("weights_int8")
    wf = _load_float_weights()
    sc = _scales_from_table()
    scale_x = patch_input_scale()
    cfg = VIT_TINY_CFG

    from PIL import Image
    with open(os.path.join(IMG_DIR, "labels.csv")) as f:
        rows = list(csv.DictReader(f))[:args.n]

    for row in rows:
        path = os.path.join(IMG_DIR, row['filename'])
        img = np.asarray(Image.open(path).convert("RGB").resize((224, 224)))
        print(f"{row['filename']}")

        x_i8 = _int8_forward_start(img, w8, sc, scale_x)
        x_f = _float_forward_start(img, wf, cfg)
        for i in range(args.layer):
            x_i8 = _vit_block_int8(x_i8, w8, sc, cfg, i)
            x_f = _float_block(x_f, wf, i, cfg)
        print(f"  entering block {args.layer}:")
        _report("x_in", x_f, x_i8)
        block_internals(x_i8, x_f, w8, wf, sc, cfg, args.layer)
        print()


if __name__ == "__main__":
    main()
