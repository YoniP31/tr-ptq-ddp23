#!/usr/bin/env python3
"""
tools/scripts/vit_tiny/deep_debug_reference.py — reference values for the
firmware's TR_DEEP_DEBUG dump (tr_vit_block_ddr in tr_tensor.c).

Recomputes, using the SAME real weights/image and the SAME primitives as
models/vit_tiny.py's forward_int8() (the validated 82%-on-50-images
reference), the values the firmware should print for block 0, one token:

  x_in[token]        pre-LayerNorm block input (patch-embed -> +CLS/pos)
  X_norm[token]       post pre-attention LayerNorm (software, real
                      mean/var/affine -- NOT the HW RMSNorm primitive)
  K_buf[token]        post K-projection (W_K[0] + b_K[0])
  V_buf[token]        post V-projection (W_V[0] + b_V[0])
  Q_h_s[token] head0  post Q-projection, head 0 only (matches the firmware's
                      scalar-fallback dump, which is per-head)
  head_out[token]     post attention, all heads concatenated (pre O-proj)
  oproj_out[token]    post O-projection + bias, pre-residual
  x[token] (pre-FFN)  post O-projection + residual, pre-FFN-LayerNorm
  xn_pre_ffn[token]   post pre-FFN LayerNorm
  ffn_h[token]        post gate matmul + bias + GELU
  ffn_out[token]      post down-projection + bias, pre-residual
  x_out[token]        post full block 0 (attention + O-proj + FFN + both
                      residuals) -- the architectural regression check
  x_out[token] (block 1)  post full block 1 too -- a boundary check, not a
                      per-stage dump (block 1's own internals only ever fire
                      in the firmware's TR_DEEP_DEBUG for block 0). Requires
                      the firmware to also run block 1, not just block 0 --
                      see the matching change in vit_inference.c.

Compare this script's output against the firmware's [DEEPDBG] lines from a
sim or FPGA run built with -DTR_DEEP_DEBUG. A mismatch pinpoints exactly
which stage the firmware's DDR-streaming integration first diverges from the
verified model.

NOTE: this script was rewritten to track the software-LayerNorm port
(commit c673515). The previous version compared against rmsnorm_hw_batch /
vit_block_forward, which is the OLD RMSNorm-based path the firmware no
longer runs -- using it now would show mismatches at every stage regardless
of whether the firmware is actually correct. If forward_int8() in
models/vit_tiny.py changes again, this script needs the same change,
mirrored per-stage (not just re-running forward_int8() as a black box --
the whole point is exposing the intermediates it doesn't return).

Usage:
  python3 tools/scripts/vit_tiny/deep_debug_reference.py --image photo.jpg --token 1
"""
import argparse, os, sys
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import (VitTinyWeights, VitTinyScales, VIT_TINY_CFG,
                             preprocess, extract_patches, patch_input_scale,
                             _layernorm_int8, _add_bias_int8, _vit_block_int8)
from infra.quant import matmul_q, saturating_add, quant as _quant
from infra.tr_math_hw import gelu_hw
from models.flash_attn import FlashAttnCfg, flash_attn_query
from scales import SCALES, OP_SCALES, LN_SCALES

W_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny")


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


def _load_image(path):
    from PIL import Image
    im = Image.open(path).convert("RGB")
    w, h = im.size
    s = 224 / min(w, h)
    im = im.resize((round(w * s), round(h * s)), Image.BICUBIC)
    w, h = im.size
    left, top = (w - 224) // 2, (h - 224) // 2
    return np.asarray(im.crop((left, top, left + 224, top + 224)), np.uint8)


def _dump(label, v):
    v = np.asarray(v).astype(int)
    print(f"{label} ({len(v)}):")
    for i in range(0, len(v), 16):
        print("  " + " ".join(str(x) for x in v[i:i + 16]))


def _load_hex_patches(path, n_patches, patch_pix):
    """Parse an image_hex.txt written by gen_image.py's _write_hex(): (196,768)
    int8 patches, row-major, two's-complement hex, 16 bytes/line. Reading this
    directly (instead of re-deriving patch_i8 from a JPEG) removes any risk of
    resize/crop/rounding mismatch with whatever image the firmware actually
    streamed to DDR -- this IS that exact byte stream."""
    vals = []
    with open(path) as f:
        for line in f:
            vals.extend(int(tok, 16) for tok in line.split())
    arr = np.asarray(vals, dtype=np.uint8)
    expect = n_patches * patch_pix
    if arr.size != expect:
        raise ValueError(f"{path}: got {arr.size} bytes, expected {expect} ({n_patches}x{patch_pix})")
    return arr.astype(np.int8).reshape(n_patches, patch_pix)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", help="the SAME image image_hex.txt was generated from")
    ap.add_argument("--hexfile", help="path to the firmware's own image_hex.txt -- "
                     "use this instead of --image to skip re-deriving patch_i8 "
                     "from a JPEG (exact bytes, no resize/crop ambiguity)")
    ap.add_argument("--token", type=int, default=1, help="token index (default 1 = first patch; 0 = CLS)")
    args = ap.parse_args()
    if not args.image and not args.hexfile:
        ap.error("pass --image or --hexfile")

    w8 = _load_weights("weights_int8")
    sc = _scales_from_table()
    scale_x = patch_input_scale()
    cfg = VIT_TINY_CFG
    tok = args.token

    if args.hexfile:
        patch_i8 = _load_hex_patches(args.hexfile, cfg.n_patches, cfg.patch_size * cfg.patch_size * 3)
    else:
        img = _load_image(args.image)
        patches = extract_patches(preprocess(img), cfg)
        patch_i8 = np.clip(np.round(patches / scale_x), -127, 127).astype(np.int8)

    # Patch embedding + bias, matching forward_int8() exactly.
    acc = patch_i8.astype(np.int32) @ w8.W_patch.T.astype(np.int32)
    x_p = _quant(acc, sc.patch_mult, sc.patch_shift)
    x_p = _add_bias_int8(x_p, w8.b_patch, sc.patch_scale)
    # saturating_add, not plain int8 "+" -- see the matching fix/comment in
    # models/vit_tiny.py's forward_int8() for why (silent int8 wraparound).
    x = saturating_add(np.vstack([w8.cls_token.astype(np.int8)[None], x_p]), w8.pos_embed.astype(np.int8))
    x = np.clip(x, -128, 127).astype(np.int8)   # (197, dim) -- block 0's input

    x_in = x[tok]

    # Pre-attention LayerNorm (software) -- ALL tokens, needed for K/V context
    # even though only `tok`'s row gets dumped/compared.
    X_norm_all = np.stack([_layernorm_int8(x[s], w8.norm1_weight[0], w8.norm1_bias[0], sc.ln1_scale[0])
                           for s in range(cfg.seq_len)])
    X_norm = X_norm_all[tok]

    K_all = np.stack([matmul_q(w8.W_K[0], X_norm_all[s], sc.proj_mult[0], sc.proj_shift[0])
                      for s in range(cfg.seq_len)])
    V_all = np.stack([matmul_q(w8.W_V[0], X_norm_all[s], sc.proj_mult[0], sc.proj_shift[0])
                      for s in range(cfg.seq_len)])
    K_all = _add_bias_int8(K_all, w8.b_K[0], sc.proj_scale[0])
    V_all = _add_bias_int8(V_all, w8.b_V[0], sc.proj_scale[0])
    K_tok, V_tok = K_all[tok], V_all[tok]

    Q_all = matmul_q(w8.W_Q[0], X_norm, sc.proj_mult[0], sc.proj_shift[0])
    Q_all = _add_bias_int8(Q_all, w8.b_Q[0], sc.proj_scale[0])
    Q_h0 = Q_all[0:cfg.head_dim]

    # Multi-head flash attention for `tok` only (HW-equivalent primitive).
    fa_cfg = FlashAttnCfg(seq_len=cfg.seq_len, head_dim=cfg.head_dim,
                          score_mult=sc.score_mult[0], score_shift=sc.score_shift[0],
                          attn_mult=sc.attn_mult[0], attn_shift=sc.attn_shift[0])
    head_out = np.zeros(cfg.dim, dtype=np.int8)
    for h in range(cfg.n_heads):
        hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
        K_h, V_h_T = K_all[:, hb:he], V_all[:, hb:he].T
        head_out[hb:he] = flash_attn_query(Q_all[hb:he], K_h, V_h_T, fa_cfg)

    oproj_out = matmul_q(w8.W_O[0], head_out, sc.oproj_mult[0], sc.oproj_shift[0])
    oproj_out = _add_bias_int8(oproj_out, w8.b_O[0], sc.oproj_scale[0])
    x_pre_ffn = saturating_add(x_in, oproj_out)

    # Pre-FFN LayerNorm (software) + gate matmul + bias + GELU + down-proj + bias
    xn_pre_ffn = _layernorm_int8(x_pre_ffn, w8.norm2_weight[0], w8.norm2_bias[0], sc.ln2_scale[0])
    pre_gelu = _quant(w8.W_gate[0].astype(np.int32) @ xn_pre_ffn.astype(np.int32),
                      sc.ffn_gate_mult[0], sc.ffn_gate_shift[0])
    pre_gelu = _add_bias_int8(pre_gelu, w8.b_gate[0], sc.fc1_scale[0])
    ffn_h = gelu_hw(pre_gelu)
    ffn_out = matmul_q(w8.W_down[0], ffn_h, sc.ffn_down_mult[0], sc.ffn_down_shift[0])
    ffn_out = _add_bias_int8(ffn_out, w8.b_down[0], sc.fc2_scale[0])

    x_out = saturating_add(x_pre_ffn, ffn_out)

    # Block-1 boundary check: block 1's attention needs K/V from ALL 197
    # tokens, not just `tok`, so it can't be hand-derived from the
    # single-token pieces above the way block 0's per-stage dumps were.
    # Instead, reuse the real, validated block forward (_vit_block_int8) for
    # block 0 in full (all tokens) -- self-consistency-checked against the
    # single-token x_out computed above -- then run it once more for block 1
    # and pull out just `tok`'s row. See vit_inference.c's matching
    # TR_DEEP_DEBUG addition: it runs blocks 0 and 1 (not just block 0) and
    # dumps this same x_out[tok] after block 1, in the same [DEEPDBG] format.
    block0_full = _vit_block_int8(x, w8, sc, cfg, 0)
    assert np.array_equal(block0_full[tok], x_out), (
        "block0_full[tok] != the single-token x_out computed above -- "
        "_vit_block_int8 and the hand-derived per-stage math above have "
        "diverged from each other, not just from the firmware. Fix this "
        "before trusting the block-1 numbers below.")
    block1_full = _vit_block_int8(block0_full, w8, sc, cfg, 1)
    x_out_block1 = block1_full[tok]

    print(f"=== deep_debug_reference: block 0, token {tok}, dim={cfg.dim} ===")
    _dump("x_in[token]  (pre-LayerNorm)", x_in)
    _dump("X_norm[token] (post-LayerNorm)", X_norm)
    _dump("K_buf[token] (post K-proj)", K_tok)
    _dump("V_buf[token] (post V-proj)", V_tok)
    _dump("Q_h_s[token] head0 (post Q-proj)", Q_h0)
    _dump("head_out[token] (post attention, all heads)", head_out)
    _dump("oproj_out[token] (post O-proj, pre-residual)", oproj_out)
    _dump("x[token] (post O-proj+residual, pre-FFN)", x_pre_ffn)
    _dump("xn_pre_ffn[token] (post pre-FFN LayerNorm)", xn_pre_ffn)
    _dump("ffn_h[token] (post gate GELU)", ffn_h)
    _dump("ffn_out[token] (post down-proj, pre-residual)", ffn_out)
    _dump("x_out[token] (post block: attn+oproj+ffn)", x_out)
    _dump("x_out[token] (post block 1: attn+oproj+ffn)", x_out_block1)


if __name__ == "__main__":
    main()
