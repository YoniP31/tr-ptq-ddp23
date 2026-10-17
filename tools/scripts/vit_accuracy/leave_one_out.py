#!/usr/bin/env python3
"""
tools/scripts/vit_accuracy/leave_one_out.py — mixed-precision leave-one-out
accuracy sweep for ViT-Tiny INT8 (Phase 2 of the quantization accuracy PoC,
see the ViT-Tiny INT8 accuracy PoC plan).

forward_float() scores 82% top-1 on the 50 real labeled images
(tools/data/vit_tiny/accuracy_images); forward_int8() scores 0%, and its
wrong predictions collapse onto a handful of classes largely independent of
the input image (see docs/platform/known_issues.md and this session's cross-image
CLS-token collapse probe).

Method: for each named block-internal stage, run the FULL 12-layer INT8
model but substitute that ONE stage's computation with the exact float
math (using the real, un-quantized weights), then requantize the result
back to int8 using the SAME calibrated scale the normal int8 pipeline
targets for that stage -- so everything else in the pipeline (upstream
error already baked into its input, downstream requantization) stays
identical. This isolates each stage's OWN quantization error contribution,
holding everything else fixed -- the standard operator-sensitivity
technique for mixed-precision quantization.

Stages covered (all have a calibrated OP_SCALES entry making the
substitution well-posed):
  qkv       -- Q/K/V projections (scales.OP_SCALES[f"L{i}_proj"])
  attn      -- softmax + attention-weighted V sum (assumed to share the
               proj scale, per calibrate_vit_tiny.py's _derive_attn_scales
               docstring: "out_int8 ~= weighted_avg(V_int8)")
  oproj     -- output projection (scales.OP_SCALES[f"L{i}_oproj"])
  ffn_gate  -- FFN gate matmul, PRE-gelu (scales.OP_SCALES[f"L{i}_fc1"])

NOT covered here: GELU and the FFN-down matmul that consumes its output.
gelu_hw()'s int8 input/output is a fixed hardware convention (internal
Q4.4 math baked into tr_math_model.hpp) with no separate calibrated Python
scale for "the real value a post-GELU int8 code represents" -- substituting
its surrounding matmuls in float would require knowing that implicit scale,
which is a separate open question, not assumed here.

Usage:
  python3 tools/scripts/vit_accuracy/leave_one_out.py --n 50
"""
import argparse, csv, os, sys, itertools
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import (VitTinyWeights, VitTinyScales, VIT_TINY_CFG,
                             preprocess, extract_patches, patch_input_scale,
                             _layernorm_vec, _layernorm_int8, _add_bias_int8,
                             _float_softmax, _float_gelu)
from infra.quant import quant as _quant, matmul_q, saturating_add
from infra.tr_math_hw import gelu_hw
from models.flash_attn import FlashAttnCfg, flash_attn_query
from scales import SCALES, OP_SCALES, LN_SCALES
from _common import _load_weights, _load_float_weights, _scales_from_table, load_image  # noqa: E402

W_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny")
IMG_DIR = os.path.join(W_DIR, "accuracy_images")

ALL_STAGES = ("qkv", "attn", "oproj", "ffn_gate")


def _dequant(x_i8, scale):
    return x_i8.astype(np.float64) * scale


def _requant(x_f, scale):
    return np.clip(np.round(x_f / scale), -128, 127).astype(np.int8)


def _vit_block_int8_loo(x, w8, wf, sc, cfg, i, override):
    """One encoder block, INT8, with `override`-named stages computed in
    exact float (using weights_float) and requantized back to the SAME
    calibrated scale the normal int8 pipeline targets for that stage."""
    seq_len = cfg.seq_len

    X_norm_i8 = np.stack([_layernorm_int8(x[s], w8.norm1_weight[i], w8.norm1_bias[i], sc.ln1_scale[i])
                          for s in range(seq_len)])

    if "qkv" in override:
        Xn_f = _dequant(X_norm_i8, sc.ln1_scale[i])
        Q_f = Xn_f @ wf.W_Q[i].T + wf.b_Q[i]
        K_f = Xn_f @ wf.W_K[i].T + wf.b_K[i]
        V_f = Xn_f @ wf.W_V[i].T + wf.b_V[i]
        Q_i8 = _requant(Q_f, sc.proj_scale[i])
        K_i8 = _requant(K_f, sc.proj_scale[i])
        V_i8 = _requant(V_f, sc.proj_scale[i])
    else:
        Q_i8 = _add_bias_int8(np.stack([matmul_q(w8.W_Q[i], X_norm_i8[s], sc.proj_mult[i], sc.proj_shift[i])
                                        for s in range(seq_len)]), w8.b_Q[i], sc.proj_scale[i])
        K_i8 = _add_bias_int8(np.stack([matmul_q(w8.W_K[i], X_norm_i8[s], sc.proj_mult[i], sc.proj_shift[i])
                                        for s in range(seq_len)]), w8.b_K[i], sc.proj_scale[i])
        V_i8 = _add_bias_int8(np.stack([matmul_q(w8.W_V[i], X_norm_i8[s], sc.proj_mult[i], sc.proj_shift[i])
                                        for s in range(seq_len)]), w8.b_V[i], sc.proj_scale[i])

    if "attn" in override:
        Q_f = _dequant(Q_i8, sc.proj_scale[i])
        K_f = _dequant(K_i8, sc.proj_scale[i])
        V_f = _dequant(V_i8, sc.proj_scale[i])
        head_out_f = np.zeros_like(Q_f)
        for h in range(cfg.n_heads):
            hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
            scale = 1.0 / np.sqrt(cfg.head_dim)
            scores = Q_f[:, hb:he] @ K_f[:, hb:he].T * scale
            attn = _float_softmax(scores, axis=-1)
            head_out_f[:, hb:he] = attn @ V_f[:, hb:he]
        head_out_i8 = _requant(head_out_f, sc.proj_scale[i])
    else:
        fa_cfg = FlashAttnCfg(seq_len=seq_len, head_dim=cfg.head_dim,
                              score_mult=sc.score_mult[i], score_shift=sc.score_shift[i],
                              attn_mult=sc.attn_mult[i], attn_shift=sc.attn_shift[i])
        head_out_i8 = np.zeros_like(x)
        for h in range(cfg.n_heads):
            hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
            K_h, V_h_T = K_i8[:, hb:he].copy(), V_i8[:, hb:he].T.copy()
            for s in range(seq_len):
                head_out_i8[s, hb:he] = flash_attn_query(Q_i8[s, hb:he], K_h, V_h_T, fa_cfg)

    if "oproj" in override:
        ho_f = _dequant(head_out_i8, sc.proj_scale[i])
        proj_f = ho_f @ wf.W_O[i].T + wf.b_O[i]
        proj_i8 = _requant(proj_f, sc.oproj_scale[i])
    else:
        proj_i8 = _add_bias_int8(np.stack([matmul_q(w8.W_O[i], head_out_i8[s], sc.oproj_mult[i], sc.oproj_shift[i])
                                           for s in range(seq_len)]), w8.b_O[i], sc.oproj_scale[i])
    x = saturating_add(x, proj_i8)

    X_norm2_i8 = np.stack([_layernorm_int8(x[s], w8.norm2_weight[i], w8.norm2_bias[i], sc.ln2_scale[i])
                           for s in range(seq_len)])

    if "ffn_all" in override:
        # Whole FFN branch (gate matmul -> GELU -> down matmul) in exact
        # float, bypassing gelu_hw()'s ambiguous internal int8 scale
        # entirely -- only requantized once at the end via the known
        # calibrated fc2_scale (same scale the normal path already uses
        # for the post-down-matmul bias-add/residual boundary).
        Xn2_f = _dequant(X_norm2_i8, sc.ln2_scale[i])
        pre_gelu_f = Xn2_f @ wf.W_gate[i].T + wf.b_gate[i]
        ffn_h_f = _float_gelu(pre_gelu_f)
        ffn_out_f = ffn_h_f @ wf.W_down[i].T + wf.b_down[i]
        ffn_out_i8 = _requant(ffn_out_f, sc.fc2_scale[i])
    else:
        if "ffn_gate" in override:
            Xn2_f = _dequant(X_norm2_i8, sc.ln2_scale[i])
            pre_gelu_f = Xn2_f @ wf.W_gate[i].T + wf.b_gate[i]
            pre_gelu_i8 = _requant(pre_gelu_f, sc.fc1_scale[i])
        else:
            pre_gelu_i8 = _add_bias_int8(np.stack([_quant(w8.W_gate[i].astype(np.int32) @ X_norm2_i8[s].astype(np.int32),
                                                           sc.ffn_gate_mult[i], sc.ffn_gate_shift[i])
                                                   for s in range(seq_len)]), w8.b_gate[i], sc.fc1_scale[i])
        ffn_h_i8 = gelu_hw(pre_gelu_i8)   # hardware GELU, see module docstring

        ffn_out_i8 = _add_bias_int8(np.stack([matmul_q(w8.W_down[i], ffn_h_i8[s], sc.ffn_down_mult[i], sc.ffn_down_shift[i])
                                              for s in range(seq_len)]), w8.b_down[i], sc.fc2_scale[i])
    x = saturating_add(x, ffn_out_i8)
    return x


def forward_int8_loo(img_uint8, w8, wf, sc, cfg, patch_scale_x, override):
    from models.vit_tiny import _add_bias_int8 as add_bias

    img = preprocess(img_uint8)
    patches = extract_patches(img, cfg)

    if "patch" in override:
        x_p_f = patches @ wf.W_patch.T + wf.b_patch
        x_p = _requant(x_p_f, sc.patch_scale)
    else:
        patch_i8 = np.clip(np.round(patches / patch_scale_x), -127, 127).astype(np.int8)
        acc = patch_i8.astype(np.int32) @ w8.W_patch.T.astype(np.int32)
        x_p = _quant(acc, sc.patch_mult, sc.patch_shift)
        x_p = add_bias(x_p, w8.b_patch, sc.patch_scale)

    cls_int8 = w8.cls_token.astype(np.int8)
    pos_int8 = w8.pos_embed.astype(np.int8)
    x = saturating_add(np.vstack([cls_int8[None], x_p]), pos_int8)

    for i in range(cfg.n_layers):
        x = _vit_block_int8_loo(x, w8, wf, sc, cfg, i, override)

    x_cls_norm_i8 = _layernorm_int8(x[0], w8.norm_weight, w8.norm_bias, sc.final_norm_scale)
    x_cls_float = x_cls_norm_i8.astype(np.float32) * sc.final_norm_scale
    logits = x_cls_float @ wf.W_head.T + wf.b_head
    return logits


def run_variant(name, override, files, labels, w8, wf, sc, cfg, scale_x):
    correct = 0
    for fname in files:
        img = load_image(os.path.join(IMG_DIR, fname))
        logits = forward_int8_loo(img, w8, wf, sc, cfg, scale_x, override)
        pred = int(np.argmax(logits))
        correct += int(pred == labels[fname])
    n = len(files)
    print(f"{name:30s} override={sorted(override)!s:35s} top-1={correct}/{n} ({100*correct/n:.1f}%)")
    return correct


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=50)
    args = ap.parse_args()

    labels = {}
    with open(os.path.join(IMG_DIR, "labels.csv")) as f:
        for row in csv.DictReader(f):
            labels[row["filename"]] = int(row["class_index"])
    files = sorted(labels.keys())[:args.n]

    w8 = _load_weights("weights_int8")
    wf = _load_float_weights()
    sc = _scales_from_table()
    cfg = VIT_TINY_CFG
    scale_x = patch_input_scale()

    variants = [
        ("baseline (all int8)", frozenset()),
        ("patch float only", frozenset({"patch"})),
        ("EVERYTHING float (only boundary-quantized)",
         frozenset({"patch", "qkv", "attn", "oproj", "ffn_all"})),
    ]

    print(f"Running {len(variants)} variants over {len(files)} images...\n")
    for name, override in variants:
        run_variant(name, override, files, labels, w8, wf, sc, cfg, scale_x)


if __name__ == "__main__":
    main()
