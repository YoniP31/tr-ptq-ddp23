#!/usr/bin/env python3
"""
tools/scripts/vit_accuracy/test_qkv_split.py — A/B test: does giving Q/K/V their
own calibrated scale (instead of one shared "fused" scale sized for the
largest of the three) fix the accuracy collapse traced to block 1?

Both variants use the SAME freshly-regenerated tools/data/scales.py (which
now has both L{i}_proj (fused, existing) and L{i}_projQ/K/V (new, additive)
-- see calibrate_vit_tiny.py). Only the QKV projection scale choice differs
between the two runs, isolating that one variable.

Usage:
  python3 tools/scripts/vit_accuracy/test_qkv_split.py --n 15
"""
import argparse, csv, os, sys
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import (VitTinyWeights, VitTinyScales, VIT_TINY_CFG,
                             preprocess, extract_patches, patch_input_scale,
                             _layernorm_int8, _add_bias_int8)
from infra.quant import quant as _quant, matmul_q, saturating_add
from infra.tr_math_hw import gelu_hw
from models.flash_attn import FlashAttnCfg, flash_attn_query
from scales import SCALES, OP_SCALES, LN_SCALES
from _common import _load_weights  # noqa: E402

W_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny")
IMG_DIR = os.path.join(W_DIR, "accuracy_images")


def _scales_from_table():
    L = lambda i, k: SCALES[f"L{i}_{k}"]
    sc = VitTinyScales(
        patch_mult=SCALES['patch_embed'][0], patch_shift=SCALES['patch_embed'][1],
        proj_mult=[L(i, 'proj')[0] for i in range(12)], proj_shift=[L(i, 'proj')[1] for i in range(12)],
        projQ_mult=[L(i, 'projQ')[0] for i in range(12)], projQ_shift=[L(i, 'projQ')[1] for i in range(12)],
        projK_mult=[L(i, 'projK')[0] for i in range(12)], projK_shift=[L(i, 'projK')[1] for i in range(12)],
        projV_mult=[L(i, 'projV')[0] for i in range(12)], projV_shift=[L(i, 'projV')[1] for i in range(12)],
        score_mult=[L(i, 'score')[0] for i in range(12)], score_shift=[L(i, 'score')[1] for i in range(12)],
        attn_mult=[L(i, 'attn')[0] for i in range(12)], attn_shift=[L(i, 'attn')[1] for i in range(12)],
        oproj_mult=[L(i, 'oproj')[0] for i in range(12)], oproj_shift=[L(i, 'oproj')[1] for i in range(12)],
        ffn_gate_mult=[L(i, 'fc1')[0] for i in range(12)], ffn_gate_shift=[L(i, 'fc1')[1] for i in range(12)],
        ffn_down_mult=[L(i, 'fc2')[0] for i in range(12)], ffn_down_shift=[L(i, 'fc2')[1] for i in range(12)],
        patch_scale=OP_SCALES['patch_embed'],
        proj_scale=[OP_SCALES[f"L{i}_proj"] for i in range(12)],
        projQ_scale=[OP_SCALES[f"L{i}_projQ"] for i in range(12)],
        projK_scale=[OP_SCALES[f"L{i}_projK"] for i in range(12)],
        projV_scale=[OP_SCALES[f"L{i}_projV"] for i in range(12)],
        oproj_scale=[OP_SCALES[f"L{i}_oproj"] for i in range(12)],
        oproj_in_scale=[OP_SCALES[f"L{i}_oproj_in"] for i in range(12)],
        fc1_scale=[OP_SCALES[f"L{i}_fc1"] for i in range(12)],
        fc2_scale=[OP_SCALES[f"L{i}_fc2"] for i in range(12)],
        ln1_scale=[LN_SCALES[f"L{i}_ln1"] for i in range(12)],
        ln2_scale=[LN_SCALES[f"L{i}_ln2"] for i in range(12)],
        final_norm_scale=LN_SCALES['final_norm'],
        score_in_scale_Q=[OP_SCALES[f"L{i}_score_in_Q"] for i in range(12)],
        score_in_scale_K=[OP_SCALES[f"L{i}_score_in_K"] for i in range(12)])
    # Split-QKV scales, kept OUTSIDE the dataclass (not wired into forward_int8
    # yet) -- this script reads them directly for the "split" variant.
    qkv = {
        'Q_mult':  [L(i, 'projQ')[0] for i in range(12)], 'Q_shift': [L(i, 'projQ')[1] for i in range(12)],
        'K_mult':  [L(i, 'projK')[0] for i in range(12)], 'K_shift': [L(i, 'projK')[1] for i in range(12)],
        'V_mult':  [L(i, 'projV')[0] for i in range(12)], 'V_shift': [L(i, 'projV')[1] for i in range(12)],
        'Q_scale': [OP_SCALES[f"L{i}_projQ"] for i in range(12)],
        'K_scale': [OP_SCALES[f"L{i}_projK"] for i in range(12)],
        'V_scale': [OP_SCALES[f"L{i}_projV"] for i in range(12)],
    }
    return sc, qkv


def _vit_block_int8_qkv(x, w8, sc, qkv, cfg, i, split):
    """Copy of _vit_block_int8, parameterized on whether Q/K/V use the
    shared fused scale (split=False, matches current forward_int8) or each
    their own calibrated scale (split=True, the hypothesis under test)."""
    X_norm = np.stack([_layernorm_int8(x[s], w8.norm1_weight[i], w8.norm1_bias[i], sc.ln1_scale[i])
                       for s in range(cfg.seq_len)])

    if split:
        Qm, Qs, Qsc = qkv['Q_mult'][i], qkv['Q_shift'][i], qkv['Q_scale'][i]
        Km, Ks, Ksc = qkv['K_mult'][i], qkv['K_shift'][i], qkv['K_scale'][i]
        Vm, Vs, Vsc = qkv['V_mult'][i], qkv['V_shift'][i], qkv['V_scale'][i]
    else:
        Qm = Km = Vm = sc.proj_mult[i]
        Qs = Ks = Vs = sc.proj_shift[i]
        Qsc = Ksc = Vsc = sc.proj_scale[i]

    Q = np.stack([matmul_q(w8.W_Q[i], X_norm[s], Qm, Qs) for s in range(cfg.seq_len)])
    K = np.stack([matmul_q(w8.W_K[i], X_norm[s], Km, Ks) for s in range(cfg.seq_len)])
    V = np.stack([matmul_q(w8.W_V[i], X_norm[s], Vm, Vs) for s in range(cfg.seq_len)])
    Q = _add_bias_int8(Q, w8.b_Q[i], Qsc)
    K = _add_bias_int8(K, w8.b_K[i], Ksc)
    V = _add_bias_int8(V, w8.b_V[i], Vsc)

    fa_cfg = FlashAttnCfg(seq_len=cfg.seq_len, head_dim=cfg.head_dim,
                          score_mult=sc.score_mult[i], score_shift=sc.score_shift[i],
                          attn_mult=sc.attn_mult[i], attn_shift=sc.attn_shift[i])
    head_out = np.zeros_like(x)
    for h in range(cfg.n_heads):
        hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
        K_h, V_h_T = K[:, hb:he].copy(), V[:, hb:he].T.copy()
        for s in range(cfg.seq_len):
            head_out[s, hb:he] = flash_attn_query(Q[s, hb:he], K_h, V_h_T, fa_cfg)

    proj = np.stack([matmul_q(w8.W_O[i], head_out[s], sc.oproj_mult[i], sc.oproj_shift[i])
                     for s in range(cfg.seq_len)])
    proj = _add_bias_int8(proj, w8.b_O[i], sc.oproj_scale[i])
    x = saturating_add(x, proj)

    X_norm2 = np.stack([_layernorm_int8(x[s], w8.norm2_weight[i], w8.norm2_bias[i], sc.ln2_scale[i])
                        for s in range(cfg.seq_len)])
    pre_gelu = np.stack([_quant(w8.W_gate[i].astype(np.int32) @ X_norm2[s].astype(np.int32),
                                sc.ffn_gate_mult[i], sc.ffn_gate_shift[i]) for s in range(cfg.seq_len)])
    pre_gelu = _add_bias_int8(pre_gelu, w8.b_gate[i], sc.fc1_scale[i])
    ffn_h = gelu_hw(pre_gelu)
    ffn_out = np.stack([matmul_q(w8.W_down[i], ffn_h[s], sc.ffn_down_mult[i], sc.ffn_down_shift[i])
                        for s in range(cfg.seq_len)])
    ffn_out = _add_bias_int8(ffn_out, w8.b_down[i], sc.fc2_scale[i])
    return saturating_add(x, ffn_out)


def forward_int8_qkv(img, w8, sc, qkv, cfg, scale_x, split):
    patches = extract_patches(preprocess(img), cfg)
    patch_i8 = np.clip(np.round(patches / scale_x), -127, 127).astype(np.int8)
    acc = patch_i8.astype(np.int32) @ w8.W_patch.T.astype(np.int32)
    x_p = _quant(acc, sc.patch_mult, sc.patch_shift)
    x_p = _add_bias_int8(x_p, w8.b_patch, sc.patch_scale)
    x = saturating_add(np.vstack([w8.cls_token.astype(np.int8)[None], x_p]), w8.pos_embed.astype(np.int8))

    for i in range(cfg.n_layers):
        x = _vit_block_int8_qkv(x, w8, sc, qkv, cfg, i, split)

    x_cls_norm_i8 = _layernorm_int8(x[0], w8.norm_weight, w8.norm_bias, sc.final_norm_scale)
    x_cls_float = x_cls_norm_i8.astype(np.float32) * sc.final_norm_scale
    W_head = w8.W_head
    if np.asarray(W_head).dtype == np.int8:
        import importlib.util
        _ws_path = os.path.join(W_DIR, "weight_scales.py")
        _spec = importlib.util.spec_from_file_location("_ws", _ws_path)
        _mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        W_head = W_head.astype(np.float32) * _mod.WEIGHT_SCALES['head_W']
    return x_cls_float @ W_head.T


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=15)
    args = ap.parse_args()

    w8 = _load_weights("weights_int8")
    sc, qkv = _scales_from_table()
    scale_x = patch_input_scale()
    cfg = VIT_TINY_CFG

    from PIL import Image
    with open(os.path.join(IMG_DIR, "labels.csv")) as f:
        rows = list(csv.DictReader(f))[:args.n]

    correct_fused, correct_split = 0, 0
    for row in rows:
        path = os.path.join(IMG_DIR, row['filename'])
        img = np.asarray(Image.open(path).convert("RGB").resize((224, 224)))
        gt = int(row['class_index'])

        logits_fused = forward_int8_qkv(img, w8, sc, qkv, cfg, scale_x, split=False)
        pred_fused = int(np.argmax(logits_fused))
        logits_split = forward_int8_qkv(img, w8, sc, qkv, cfg, scale_x, split=True)
        pred_split = int(np.argmax(logits_split))

        correct_fused += (pred_fused == gt)
        correct_split += (pred_split == gt)
        print(f"{row['filename']:35s} gt={gt:4d}  fused_pred={pred_fused:4d}"
              f"({'OK' if pred_fused==gt else '  '})  split_pred={pred_split:4d}"
              f"({'OK' if pred_split==gt else '  '})")

    n = len(rows)
    print()
    print(f"fused (current, shared Q/K/V scale): {correct_fused}/{n}")
    print(f"split (Q/K/V each own scale):        {correct_split}/{n}")


if __name__ == "__main__":
    main()
