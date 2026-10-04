"""Shared setup and helpers for the ViT-Tiny accuracy-investigation scripts in this
folder (layer_diagnostic, block_internals_diagnostic, leave_one_out, per_channel_probe,
reintroduce_ops, test_qkv_split, eval_calibration, deep_debug_reference).

Puts tools/ and tools/data on sys.path, and provides the loaders that each script used
to define its own identical copy of. Loader bodies are unchanged from those copies.
"""
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import VitTinyWeights, VitTinyScales  # noqa: E402
from scales import SCALES, OP_SCALES, LN_SCALES  # noqa: E402

W_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny")
IMG_DIR = os.path.join(W_DIR, "accuracy_images")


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


def _load_float_weights():
    d = os.path.join(W_DIR, "weights_float")
    ldf = lambda n: np.load(os.path.join(d, f"{n}.npy"))
    return VitTinyWeights(
        W_Q=[ldf(f"layer_{i}_W_Q") for i in range(12)], W_K=[ldf(f"layer_{i}_W_K") for i in range(12)],
        W_V=[ldf(f"layer_{i}_W_V") for i in range(12)], W_O=[ldf(f"layer_{i}_W_O") for i in range(12)],
        W_gate=[ldf(f"layer_{i}_W_gate") for i in range(12)], W_down=[ldf(f"layer_{i}_W_down") for i in range(12)],
        W_patch=ldf("patch_W"), pos_embed=ldf("pos_embed"), cls_token=ldf("cls_token"), W_head=ldf("head_W"),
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


def load_image(path):
    from PIL import Image
    im = Image.open(path).convert("RGB")
    w, h = im.size
    s = 224 / min(w, h)
    im = im.resize((round(w * s), round(h * s)), Image.BICUBIC)
    w, h = im.size
    left, top = (w - 224) // 2, (h - 224) // 2
    return np.asarray(im.crop((left, top, left + 224, top + 224)), np.uint8)
