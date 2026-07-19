#!/usr/bin/env python3
"""
tools/scripts/vit_tiny/eval_calibration.py — accuracy + RMSNorm-collapse
harness for the ViT-Tiny INT8 calibration (docs/roadmap.md Phase 9).

Runs forward_float and forward_int8 (the same reference forward_int8 the
firmware's tr_vit_block_ddr matches — see docs/architecture/hardware_matmul.md)
over a calibration image set, and reports:

  - top-1 / top-5 agreement, and Spearman rank correlation of the full 1000-way
    logit vector, between the INT8 model and its own float baseline (the metric
    that matters here — how much the hardware datapath's quantization degrades
    the model, not absolute ImageNet accuracy, which neither model attempts on
    synthetic images). Rank correlation is the more informative of the two on
    synthetic/out-of-distribution images: the float model itself is often
    barely confident (top-5 logits nearly tied), so top-1 exact-match is a
    coin flip independent of quantization quality — watch correlation trend.
  - per-layer RMSNorm Σx² collapse fraction (fraction of the 8-element groups
    fed to rmsnorm_hw below the ~3000 valid-range floor — see
    tools/models/rmsnorm.py). This is the root cause tracked in
    docs/known_issues.md ("the encoder is a near-no-op").
  - post-block activation saturation fraction (|x| in {-128,127}).

Usage (from repo root):
  python3 tools/scripts/vit_tiny/eval_calibration.py [--n N] [--images-dir DIR]
"""
import argparse, os, sys
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import (VitTinyWeights, VitTinyScales, VIT_TINY_CFG,
                             forward_float, forward_int8, patch_input_scale)
from scales import SCALES, OP_SCALES, LN_SCALES
from calib_images import make_calib_set

W_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny")
RMSNORM_FLOOR = 3000   # see tools/models/rmsnorm.py


def _load_weights(sub):
    d = os.path.join(W_DIR, sub)
    ld = lambda n: np.load(os.path.join(d, f"{n}.npy"))
    ldf = lambda n: np.load(os.path.join(W_DIR, "weights_float", f"{n}.npy"))
    return VitTinyWeights(
        W_Q=[ld(f"layer_{i}_W_Q") for i in range(12)], W_K=[ld(f"layer_{i}_W_K") for i in range(12)],
        W_V=[ld(f"layer_{i}_W_V") for i in range(12)], W_O=[ld(f"layer_{i}_W_O") for i in range(12)],
        W_gate=[ld(f"layer_{i}_W_gate") for i in range(12)], W_down=[ld(f"layer_{i}_W_down") for i in range(12)],
        W_patch=ld("patch_W"), pos_embed=ld("pos_embed"), cls_token=ld("cls_token"), W_head=ld("head_W"),
        norm_weight=ldf("norm_weight"), norm_bias=ldf("norm_bias"),
        norm1_weight=[ldf(f"layer_{i}_norm1_weight") for i in range(12)],
        norm1_bias=[ldf(f"layer_{i}_norm1_bias") for i in range(12)],
        norm2_weight=[ldf(f"layer_{i}_norm2_weight") for i in range(12)],
        norm2_bias=[ldf(f"layer_{i}_norm2_bias") for i in range(12)],
        b_Q=[ldf(f"layer_{i}_b_Q") for i in range(12)],
        b_K=[ldf(f"layer_{i}_b_K") for i in range(12)],
        b_V=[ldf(f"layer_{i}_b_V") for i in range(12)],
        b_O=[ldf(f"layer_{i}_b_O") for i in range(12)],
        b_gate=[ldf(f"layer_{i}_b_gate") for i in range(12)],
        b_down=[ldf(f"layer_{i}_b_down") for i in range(12)],
        b_patch=ldf("patch_b"), b_head=ldf("head_b"))


def _scales_from_table():
    L = lambda i, k: SCALES[f"L{i}_{k}"]
    return VitTinyScales(
        patch_mult=SCALES['patch_embed'][0], patch_shift=SCALES['patch_embed'][1],
        proj_mult=[L(i, 'proj')[0] for i in range(12)], proj_shift=[L(i, 'proj')[1] for i in range(12)],
        score_mult=[L(i, 'score')[0] for i in range(12)], score_shift=[L(i, 'score')[1] for i in range(12)],
        attn_mult=[L(i, 'attn')[0] for i in range(12)], attn_shift=[L(i, 'attn')[1] for i in range(12)],
        oproj_mult=[L(i, 'oproj')[0] for i in range(12)], oproj_shift=[L(i, 'oproj')[1] for i in range(12)],
        ffn_gate_mult=[L(i, 'fc1')[0] for i in range(12)], ffn_gate_shift=[L(i, 'fc1')[1] for i in range(12)],
        ffn_down_mult=[L(i, 'fc2')[0] for i in range(12)], ffn_down_shift=[L(i, 'fc2')[1] for i in range(12)],
        patch_scale=OP_SCALES['patch_embed'],
        proj_scale=[OP_SCALES[f"L{i}_proj"] for i in range(12)],
        oproj_scale=[OP_SCALES[f"L{i}_oproj"] for i in range(12)],
        fc1_scale=[OP_SCALES[f"L{i}_fc1"] for i in range(12)],
        fc2_scale=[OP_SCALES[f"L{i}_fc2"] for i in range(12)],
        ln1_scale=[LN_SCALES[f"L{i}_ln1"] for i in range(12)],
        ln2_scale=[LN_SCALES[f"L{i}_ln2"] for i in range(12)],
        final_norm_scale=LN_SCALES['final_norm'])


def _topk(logits, k=5):
    return list(np.argsort(logits)[::-1][:k])


def _spearman(a, b):
    """Rank correlation between two logit vectors (no scipy dependency)."""
    ra = np.argsort(np.argsort(a))
    rb = np.argsort(np.argsort(b))
    ra = ra - ra.mean(); rb = rb - rb.mean()
    denom = np.sqrt((ra * ra).sum() * (rb * rb).sum())
    return float((ra * rb).sum() / denom) if denom > 0 else 0.0


def run(n_images=32, images_dir=None):
    wf = _load_weights("weights_float")
    w8 = _load_weights("weights_int8")
    sc = _scales_from_table()
    scale_x = patch_input_scale()

    imgs = make_calib_set(n_images, images_dir=images_dir)

    top1_match = 0
    top5_overlap = []
    rank_corr = []
    collapse = {'pre_attn': [], 'pre_ffn': []}   # flat Σx² samples, all layers/images
    per_layer_collapse = {i: {'pre_attn': [], 'pre_ffn': []} for i in range(12)}

    for img in imgs:
        lf = forward_float(img, wf)
        stats = {}
        li = forward_int8(img, w8, sc, patch_scale_x=scale_x, stats=stats)

        cf, ci = int(np.argmax(lf)), int(np.argmax(li))
        top1_match += int(cf == ci)
        top5_overlap.append(len(set(_topk(lf)) & set(_topk(li))) / 5.0)
        rank_corr.append(_spearman(lf, li))

        for layer_idx, layer_stats in stats.items():
            for tag in ('pre_attn', 'pre_ffn'):
                vals = layer_stats.get(tag, [])
                collapse[tag].extend(vals)
                per_layer_collapse[layer_idx][tag].extend(vals)

    n = len(imgs)
    print(f"=== Calibration accuracy report ({n} images"
          f"{', real photos' if images_dir else ', synthetic set'}) ===\n")
    print(f"top-1 agreement (int8 vs float) : {top1_match}/{n} ({100*top1_match/n:.0f}%)")
    print(f"top-5 overlap (avg fraction)     : {np.mean(top5_overlap):.2f}")
    print(f"logit rank correlation (avg)     : {np.mean(rank_corr):.3f}  "
          f"(1000-way Spearman, float vs int8 — robust to near-tied top-5 on OOD images)\n")

    for tag in ('pre_attn', 'pre_ffn'):
        vals = np.array(collapse[tag])
        frac = float(np.mean(vals < RMSNORM_FLOOR))
        print(f"RMSNorm collapse [{tag}]: {100*frac:.1f}% of groups have "
              f"Σx² < {RMSNORM_FLOOR}  (median Σx² = {np.median(vals):.0f}, "
              f"mean = {vals.mean():.0f})")

    print("\nPer-layer collapse fraction (pre_attn / pre_ffn):")
    for i in range(12):
        a = np.array(per_layer_collapse[i]['pre_attn'])
        f = np.array(per_layer_collapse[i]['pre_ffn'])
        fa = 100 * np.mean(a < RMSNORM_FLOOR) if len(a) else float('nan')
        ff = 100 * np.mean(f < RMSNORM_FLOOR) if len(f) else float('nan')
        print(f"  layer {i:2d}: {fa:5.1f}%  /  {ff:5.1f}%")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=32, help="number of calibration images")
    ap.add_argument("--images-dir", type=str, default=None, help="folder of real images (else synthetic set)")
    args = ap.parse_args()
    run(args.n, args.images_dir)
