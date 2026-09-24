#!/usr/bin/env python3
"""
tools/scripts/vit_accuracy/layer_diagnostic.py — per-block quantization-error
attribution for ViT-Tiny INT8.

forward_int8() is now proven bit-exact against real FPGA hardware for block 0
(see deep_debug_reference.py), and reproduces the real hardware's 0/15
accuracy result end-to-end in pure Python. That means whatever is destroying
accuracy can now be hunted down here, without touching the FPGA at all.

Method: run BOTH forward_float() (the float, HW-equivalent-architecture
reference -- real softmax, real GELU, no quantization at all) and
forward_int8() block-by-block in lockstep, on the SAME image. At each block
boundary, compare the CLS token's (token 0's) float activation against the
int8 activation via Pearson correlation (scale-invariant -- the int8 residual
stream's implicit scale isn't tracked explicitly per-block, so an exact
dequantized error isn't directly computable without assuming it, but
correlation reveals whether the RIGHT SIGNAL survives, which is what
matters for argmax-based classification). A block where correlation craters
is where quantization is destroying the signal, not just adding proportional
noise.

Also reports each layer's Σx² collapse fraction (existing forward_int8
`stats` mechanism) as a second, independent signal.

Usage:
  python3 tools/scripts/vit_accuracy/layer_diagnostic.py --n 5
"""
import argparse, csv, os, sys
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import (VitTinyWeights, VitTinyScales, VIT_TINY_CFG,
                             preprocess, extract_patches, patch_input_scale,
                             _float_block, _vit_block_int8, _layernorm_vec,
                             _add_bias_int8, _layernorm_int8)
from infra.quant import quant as _quant, saturating_add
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


def _per_token_corr(x_f, x_i8):
    """Per-token (row-wise) correlation over the channel dim, for ALL tokens
    -- not just CLS. Returns (min, mean, max) across the 197 tokens. Tells us
    whether a stage is uniformly good/bad across the sequence, or whether
    CLS alone (which is all the block-0 [DEEPDBG] dumps ever checked) is
    hiding a problem already present in other tokens."""
    n = x_f.shape[0]
    cs = np.array([_corr(x_f[s], x_i8[s]) for s in range(n)])
    cs = cs[~np.isnan(cs)]
    if len(cs) == 0:
        return float('nan'), float('nan'), float('nan')
    return float(cs.min()), float(cs.mean()), float(cs.max())


def _int8_forward_start(img, w8, sc, scale_x):
    patches = extract_patches(preprocess(img), VIT_TINY_CFG)
    patch_i8 = np.clip(np.round(patches / scale_x), -127, 127).astype(np.int8)
    acc = patch_i8.astype(np.int32) @ w8.W_patch.T.astype(np.int32)
    x_p = _quant(acc, sc.patch_mult, sc.patch_shift)
    x_p = _add_bias_int8(x_p, w8.b_patch, sc.patch_scale)
    x = saturating_add(np.vstack([w8.cls_token.astype(np.int8)[None], x_p]), w8.pos_embed.astype(np.int8))
    return x


def _float_forward_start(img, wf, cfg):
    img_p = preprocess(img)
    patches = extract_patches(img_p, cfg)
    x_p = patches @ wf.W_patch.T + wf.b_patch
    x = np.vstack([wf.cls_token[None], x_p]) + wf.pos_embed
    return x


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=5, help="number of accuracy-set images to run")
    args = ap.parse_args()

    w8 = _load_weights("weights_int8")
    wf = _load_float_weights()
    sc = _scales_from_table()
    scale_x = patch_input_scale()
    cfg = VIT_TINY_CFG

    from PIL import Image
    with open(os.path.join(IMG_DIR, "labels.csv")) as f:
        rows = list(csv.DictReader(f))[:args.n]

    n_layers = cfg.n_layers
    corr_sum = np.zeros(n_layers + 1)   # index 0 = embed output, 1..12 = after block i-1
    n_images = 0

    for row in rows:
        path = os.path.join(IMG_DIR, row['filename'])
        img = np.asarray(Image.open(path).convert("RGB").resize((224, 224)))

        x_i8 = _int8_forward_start(img, w8, sc, scale_x)
        x_f = _float_forward_start(img, wf, cfg)
        corr_sum[0] += _corr(x_f[0], x_i8[0])
        per_layer = [_corr(x_f[0], x_i8[0])]
        all_tok = {"embed": _per_token_corr(x_f, x_i8)}

        stats_layer = {}
        for i in range(n_layers):
            x_i8 = _vit_block_int8(x_i8, w8, sc, cfg, i, layer_stats=stats_layer)
            x_f = _float_block(x_f, wf, i, cfg)
            c = _corr(x_f[0], x_i8[0])
            corr_sum[i + 1] += c
            per_layer.append(c)
            if i in (0, 1):
                all_tok[f"block{i}"] = _per_token_corr(x_f, x_i8)

        # Final prediction comparison
        cls_norm_f = _layernorm_vec(x_f[0], wf.norm_weight, wf.norm_bias)
        logits_f = cls_norm_f @ wf.W_head.T + wf.b_head
        pred_f = int(np.argmax(logits_f))

        cls_norm_i8 = _layernorm_int8(x_i8[0], w8.norm_weight, w8.norm_bias, sc.final_norm_scale)
        cls_float_i8 = cls_norm_i8.astype(np.float32) * sc.final_norm_scale
        W_head = w8.W_head
        if np.asarray(W_head).dtype == np.int8:
            import importlib.util
            _ws_path = os.path.join(ROOT, "tools", "data", "vit_tiny", "weight_scales.py")
            _spec = importlib.util.spec_from_file_location("_ws", _ws_path)
            _mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            W_head = W_head.astype(np.float32) * _mod.WEIGHT_SCALES['head_W']
        logits_i8 = cls_float_i8 @ W_head.T
        pred_i8 = int(np.argmax(logits_i8))

        gt = int(row['class_index'])
        n_images += 1
        print(f"{row['filename']:35s} gt={gt:4d} float_pred={pred_f:4d}({'OK' if pred_f==gt else '  '}) "
              f"int8_pred={pred_i8:4d}({'OK' if pred_i8==gt else '  '})")
        print("  per-block CLS-token correlation (float vs int8): " +
              " ".join(f"{c:+.2f}" for c in per_layer))
        print("  ALL-token correlation (min/mean/max over all 197 tokens):")
        for lbl, (lo, mean, hi) in all_tok.items():
            print(f"    {lbl:8s} min={lo:+.2f} mean={mean:+.2f} max={hi:+.2f}")

    print()
    print("Average CLS-token correlation, per stage, across all images:")
    labels = ["embed"] + [f"block{i}" for i in range(n_layers)]
    for lbl, c in zip(labels, corr_sum / n_images):
        bar = "#" * max(0, int((c + 1) * 20))
        print(f"  {lbl:8s} {c:+.3f}  {bar}")


if __name__ == "__main__":
    main()
