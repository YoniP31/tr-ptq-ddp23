#!/usr/bin/env python3
"""
tools/scripts/vit_tiny/gen_image.py — quantise a real image into the INT8 patch
stream the ViT-Tiny firmware consumes, and print the reference class.

Pipeline (must match the firmware's on-device patch embedding):

    image (224x224x3 uint8)
      → preprocess         : ImageNet mean/std normalisation      (float)
      → extract_patches    : 196 patches of 16*16*3 = 768 floats    (float)
      → quantise           : patch_int8 = clip(round(patch/scale_x))  (INT8)
      → image_hex.txt      : 196*768 = 150528 INT8 bytes, DDR hex format

The firmware then streams image_hex.txt to DDR and runs, per token, the INT8×INT8
patch embedding  X[tok] = requant(W_patch_int8 @ patch_int8, patch_mult, patch_shift)
on the XBOX accelerator, exactly reproducing the quantisation used here.

`scale_x` is the patch-input activation scale — the SAME quantity the calibration
used to derive (patch_mult, patch_shift).  It is recomputed here deterministically
(percentile 99.9 of |preprocessed pixels| over fixed-seed random images, matching
calibrate_vit_tiny.py) so the host quantisation and the firmware requant agree.

Usage:
  python3 tools/scripts/vit_tiny/gen_image.py [--image PATH]
    --image PATH   a real photo (any size; centre-cropped/resized to 224x224).
                   Omitted → a deterministic well-conditioned test pattern.

Outputs (written where the firmware opens them):
  src/ips/pulpenix_sw/apps/vit_inference/image_hex.txt
  tools/data/vit_tiny/image_hex.txt
Also prints the reference top-5 for float and INT8 models on this image.
"""
import argparse, os, sys
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import (VitTinyWeights, VitTinyScales, forward_float,
                             preprocess, extract_patches)
from models.vit_block import VitBlockCfg, VitBlockWeights, forward as blk_forward
from scales import SCALES

W_DIR   = os.path.join(ROOT, "tools", "data", "vit_tiny")
APP_DIR = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "vit_inference")
N_PATCH, PATCH_PIX = 196, 768


def _load_weights(sub):
    d = os.path.join(W_DIR, sub)
    ld = lambda n: np.load(os.path.join(d, f"{n}.npy"))
    return VitTinyWeights(
        W_Q=[ld(f"layer_{i}_W_Q") for i in range(12)], W_K=[ld(f"layer_{i}_W_K") for i in range(12)],
        W_V=[ld(f"layer_{i}_W_V") for i in range(12)], W_O=[ld(f"layer_{i}_W_O") for i in range(12)],
        W_gate=[ld(f"layer_{i}_W_gate") for i in range(12)], W_down=[ld(f"layer_{i}_W_down") for i in range(12)],
        W_patch=ld("patch_W"), pos_embed=ld("pos_embed"), cls_token=ld("cls_token"), W_head=ld("head_W"))


def _patch_input_scale():
    """Recompute scale_x exactly as calibrate_vit_tiny.py: percentile 99.9 of
    |preprocessed pixels| over fixed-seed random images."""
    rng = np.random.default_rng(0)
    flat = [preprocess(rng.integers(0, 256, (224, 224, 3), np.uint8)).ravel() for _ in range(64)]
    return float(np.percentile(np.abs(np.concatenate(flat)), 99.9)) / 127.0


def _test_image():
    """Deterministic well-conditioned pattern (not a real photo, but non-degenerate)."""
    yy, xx = np.mgrid[0:224, 0:224].astype(np.float32) / 224.0
    img = np.stack([0.5 + 0.4 * np.sin(6 * xx) * np.cos(4 * yy),
                    0.5 + 0.4 * np.cos(5 * yy + xx),
                    0.5 + 0.4 * np.sin(3 * xx + 5 * yy)], axis=-1)
    return np.clip(img * 255, 0, 255).astype(np.uint8)


def _load_image(path):
    from PIL import Image
    im = Image.open(path).convert("RGB")
    # Resize shorter side to 224 then centre-crop (standard eval transform).
    w, h = im.size
    s = 224 / min(w, h)
    im = im.resize((round(w * s), round(h * s)), Image.BICUBIC)
    w, h = im.size
    left, top = (w - 224) // 2, (h - 224) // 2
    return np.asarray(im.crop((left, top, left + 224, top + 224)), np.uint8)


def _scales_from_table():
    L = lambda i, k: SCALES[f"L{i}_{k}"]
    return VitTinyScales(
        patch_mult=SCALES['patch_embed'][0], patch_shift=SCALES['patch_embed'][1],
        proj_mult=[L(i, 'proj')[0] for i in range(12)], proj_shift=[L(i, 'proj')[1] for i in range(12)],
        score_mult=[L(i, 'score')[0] for i in range(12)], score_shift=[L(i, 'score')[1] for i in range(12)],
        attn_mult=[L(i, 'attn')[0] for i in range(12)], attn_shift=[L(i, 'attn')[1] for i in range(12)],
        oproj_mult=[L(i, 'oproj')[0] for i in range(12)], oproj_shift=[L(i, 'oproj')[1] for i in range(12)],
        ffn_gate_mult=[L(i, 'fc1')[0] for i in range(12)], ffn_gate_shift=[L(i, 'fc1')[1] for i in range(12)],
        ffn_down_mult=[L(i, 'fc2')[0] for i in range(12)], ffn_down_shift=[L(i, 'fc2')[1] for i in range(12)])


def _ref_int8(patch_i8, w8, sc):
    """Reference INT8 forward from the SAME int8 patches the firmware uses.
    (Numpy flash-attention reference — approximates the firmware within int8
    implementation differences; used as a sanity class, not a bit-exact match.)"""
    acc = patch_i8.astype(np.int32) @ w8.W_patch.T.astype(np.int32)          # int8 matmul
    xp = np.clip(np.round(acc * sc.patch_mult / (1 << sc.patch_shift)), -128, 127).astype(np.int8)
    x = np.vstack([w8.cls_token.astype(np.int8)[None], xp]).astype(np.int32) + w8.pos_embed.astype(np.int8)
    x = np.clip(x, -128, 127).astype(np.int8)
    for i in range(12):
        bc = VitBlockCfg(197, 192, 3, 768,
                         sc.proj_mult[i], sc.proj_shift[i], sc.score_mult[i], sc.score_shift[i],
                         sc.attn_mult[i], sc.attn_shift[i], sc.oproj_mult[i], sc.oproj_shift[i],
                         sc.ffn_gate_mult[i], sc.ffn_gate_shift[i], sc.ffn_down_mult[i], sc.ffn_down_shift[i])
        bw = VitBlockWeights(w8.W_Q[i], w8.W_K[i], w8.W_V[i], w8.W_O[i], w8.W_gate[i], w8.W_down[i])
        x = blk_forward(x, bw, bc)
    return x[0].astype(np.float32) @ w8.W_head.T


def _write_hex(path, data_i8):
    b = (data_i8.astype(np.int16) & 0xFF).astype(np.uint8).ravel()
    with open(path, "w") as f:
        for i in range(0, len(b), 16):
            f.write(" ".join(f"{v:02x}" for v in b[i:i+16]) + "\n")


def top5(logits):
    idx = np.argsort(logits)[::-1][:5]
    return list(zip(idx.tolist(), np.round(logits[idx], 1).tolist()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", type=str, default=None, help="path to a real image (else a test pattern)")
    args = ap.parse_args()

    wf, w8 = _load_weights("weights_float"), _load_weights("weights_int8")
    sc = _scales_from_table()
    scale_x = _patch_input_scale()

    img = _load_image(args.image) if args.image else _test_image()
    src = args.image if args.image else "generated test pattern"

    patches = extract_patches(preprocess(img))                       # (196,768) float
    patch_i8 = np.clip(np.round(patches / scale_x), -127, 127).astype(np.int8)

    for out in (os.path.join(W_DIR, "image_hex.txt"), os.path.join(APP_DIR, "image_hex.txt")):
        _write_hex(out, patch_i8)

    print(f"[gen_image] source          : {src}")
    print(f"[gen_image] scale_x         : {scale_x:.6f}  (1/scale_x = {1/scale_x:.1f})")
    print(f"[gen_image] |patch_i8| range: [{patch_i8.min()}, {patch_i8.max()}]")
    print(f"[gen_image] wrote image_hex.txt ({N_PATCH*PATCH_PIX} bytes) to app + data dirs")
    print(f"[gen_image] float  top5     : {top5(forward_float(img, wf))}")
    print(f"[gen_image] int8   top5     : {top5(_ref_int8(patch_i8, w8, sc))}")
    print(f"[gen_image] → firmware class should track the int8 top-1 (input-dependent).")


if __name__ == "__main__":
    main()
