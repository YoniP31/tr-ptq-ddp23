#!/usr/bin/env python3
"""
tools/scripts/vit_accuracy/per_channel_probe.py — is a fully-INT8 ViT-Tiny even
possible with PER-CHANNEL activation scales, before touching per-tensor width?

Prior result (leave_one_out.py, "EVERYTHING float, only boundary-quantized"):
even with every matmul/attention/GELU computed in EXACT float (real
un-quantized weights), round-tripping the residual stream and every
intermediate activation through a single PER-TENSOR int8 scale at each of
~6 checkpoints per layer (~72 round-trips total) still collapses accuracy to
0/5, with float-vs-quantized logit correlation of only 0.25 on a
representative image. That rules out every individual operator's own math
(softmax, GELU, attention) as the cause -- what's left is the boundary
quantization itself.

This script re-runs the SAME idea (exact float math everywhere, only
round-trip each checkpoint through int8) but with PER-CHANNEL dynamic scales
instead of one shared per-tensor scalar: scale[c] = max_token(|x[:,c]|) / 127,
i.e. the best-case scale for THIS tensor, one per channel, computed on the
fly from the tensor itself (an oracle/upper-bound test -- real hardware would
need either calibrated static per-channel scales or dynamic-range-tracking
logic; this establishes whether per-channel granularity can work AT ALL
before worrying about how to deploy it).

Weights stay exact float throughout (not quantized) -- this isolates
ACTIVATION quantization granularity as the only variable, since substituting
real float weights in place of the int8 ones was already shown NOT to help
on its own (leave_one_out.py's "patch float only" / per-stage tests).

Usage:
  python3 tools/scripts/vit_accuracy/per_channel_probe.py --n 10
"""
import argparse, csv, os, sys
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import (VitTinyWeights, VIT_TINY_CFG, preprocess, extract_patches,
                             _layernorm_vec, _float_softmax, _float_gelu)
from _common import _load_float_weights, load_image  # noqa: E402

W_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny")
IMG_DIR = os.path.join(W_DIR, "accuracy_images")


def _pc_roundtrip(x_f, enabled=True):
    """Round x_f:(seq,dim) through per-channel dynamic int8, in place of the
    real hardware's single per-tensor scale. enabled=False is a no-op path
    used for the "exact float, no quantization at all" upper-bound check."""
    if not enabled:
        return x_f
    scale = np.maximum(np.max(np.abs(x_f), axis=0), 1e-8) / 127.0   # (dim,)
    x_i8 = np.clip(np.round(x_f / scale), -127, 127)
    return x_i8 * scale


def _pt_roundtrip(x_f):
    """Per-TENSOR dynamic int8 round-trip (one shared scale for the whole
    tensor), for a same-methodology comparison point against per-channel."""
    scale = max(np.max(np.abs(x_f)), 1e-8) / 127.0
    x_i8 = np.clip(np.round(x_f / scale), -127, 127)
    return x_i8 * scale


def noop_roundtrip(x, key):
    return x


def dynamic_pc_roundtrip(x, key):
    return _pc_roundtrip(x, enabled=True)


def dynamic_pt_roundtrip(x, key):
    return _pt_roundtrip(x)


def make_calibration_roundtrip(stats):
    """Records per-channel max-abs at each checkpoint, over calibration
    images, without quantizing (calibration runs on exact float values --
    matches how calibrate_vit_tiny.py's existing per-tensor OP_SCALES are
    derived from float activation statistics, just per-channel here)."""
    def rt(x, key):
        m = np.max(np.abs(x), axis=0)
        stats[key] = np.maximum(stats.get(key, m), m)
        return x
    return rt


def make_static_pc_roundtrip(static_scales):
    """Static per-channel int8 round-trip using precomputed scale vectors
    (one per checkpoint, from make_calibration_roundtrip's stats)."""
    def rt(x, key):
        scale = static_scales[key]
        x_i8 = np.clip(np.round(x / scale), -127, 127)
        return x_i8 * scale
    return rt


def calibrate_static_pc_scales(files, wf, cfg):
    stats = {}
    rt = make_calibration_roundtrip(stats)
    for fname in files:
        img = load_image(os.path.join(IMG_DIR, fname))
        forward_quantized(img, wf, cfg, rt)
    return {k: np.maximum(v, 1e-8) / 127.0 for k, v in stats.items()}


def _block_quantized(x, wf, cfg, i, roundtrip):
    """roundtrip(x, key) -- key identifies the checkpoint, so calibration can
    record per-checkpoint per-channel stats and static mode can look up the
    right precomputed scale vector."""
    seq_len = cfg.seq_len
    X_norm = np.stack([_layernorm_vec(x[s], wf.norm1_weight[i], wf.norm1_bias[i]) for s in range(seq_len)])
    X_norm = roundtrip(X_norm, f"L{i}_ln1")

    Q = X_norm @ wf.W_Q[i].T + wf.b_Q[i]
    K = X_norm @ wf.W_K[i].T + wf.b_K[i]
    V = X_norm @ wf.W_V[i].T + wf.b_V[i]
    Q = roundtrip(Q, f"L{i}_Q")
    K = roundtrip(K, f"L{i}_K")
    V = roundtrip(V, f"L{i}_V")

    head_out = np.zeros_like(x)
    for h in range(cfg.n_heads):
        hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
        scale = 1.0 / np.sqrt(cfg.head_dim)
        scores = Q[:, hb:he] @ K[:, hb:he].T * scale
        attn = _float_softmax(scores, axis=-1)
        head_out[:, hb:he] = attn @ V[:, hb:he]
    head_out = roundtrip(head_out, f"L{i}_attn")

    proj = head_out @ wf.W_O[i].T + wf.b_O[i]
    proj = roundtrip(proj, f"L{i}_oproj")
    x = x + proj
    x = roundtrip(x, f"L{i}_x_postattn")

    X_norm2 = np.stack([_layernorm_vec(x[s], wf.norm2_weight[i], wf.norm2_bias[i]) for s in range(seq_len)])
    X_norm2 = roundtrip(X_norm2, f"L{i}_ln2")

    ffn_h = _float_gelu(X_norm2 @ wf.W_gate[i].T + wf.b_gate[i])
    ffn_h = roundtrip(ffn_h, f"L{i}_ffn_h")
    ffn_out = ffn_h @ wf.W_down[i].T + wf.b_down[i]
    ffn_out = roundtrip(ffn_out, f"L{i}_ffn_out")
    x = x + ffn_out
    x = roundtrip(x, f"L{i}_x_postffn")
    return x


def forward_quantized(img_uint8, wf, cfg, roundtrip):
    img = preprocess(img_uint8)
    patches = extract_patches(img, cfg)
    x_p = patches @ wf.W_patch.T + wf.b_patch
    x_p = roundtrip(x_p, "patch_embed")
    x = np.vstack([wf.cls_token[None], x_p]) + wf.pos_embed
    x = roundtrip(x, "embed")
    for i in range(cfg.n_layers):
        x = _block_quantized(x, wf, cfg, i, roundtrip)
    cls_norm = _layernorm_vec(x[0], wf.norm_weight, wf.norm_bias)
    logits = cls_norm @ wf.W_head.T + wf.b_head
    return logits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=10)
    args = ap.parse_args()

    labels = {}
    with open(os.path.join(IMG_DIR, "labels.csv")) as f:
        for row in csv.DictReader(f):
            labels[row["filename"]] = int(row["class_index"])
    files = sorted(labels.keys())[:args.n]

    wf = _load_float_weights()
    cfg = VIT_TINY_CFG

    print("Calibrating static per-channel scales on the same 50 real images "
          "(quick sanity pass -- a clean held-out calibration set is the "
          "proper follow-up, not done here)...")
    static_scales = calibrate_static_pc_scales(files, wf, cfg)
    static_rt = make_static_pc_roundtrip(static_scales)

    variants = [
        ("no quantization (sanity == forward_float)", noop_roundtrip),
        ("per-TENSOR dynamic int8 (1 scale/tensor)", dynamic_pt_roundtrip),
        ("per-CHANNEL dynamic int8 (oracle, 1 scale/channel)", dynamic_pc_roundtrip),
        ("per-CHANNEL STATIC int8 (calibrated, 1 scale/channel)", static_rt),
    ]

    print(f"\nRunning {len(variants)} variants over {len(files)} images...\n")
    for name, roundtrip in variants:
        correct = 0
        for fname in files:
            img = load_image(os.path.join(IMG_DIR, fname))
            logits = forward_quantized(img, wf, cfg, roundtrip)
            pred = int(np.argmax(logits))
            correct += int(pred == labels[fname])
        n = len(files)
        print(f"{name:55s} top-1={correct}/{n} ({100*correct/n:.1f}%)")


if __name__ == "__main__":
    main()
