#!/usr/bin/env python3
"""
tools/scripts/vit_tiny/deep_debug_reference.py — reference values for the
firmware's TR_DEEP_DEBUG dump (tr_vit_block_ddr in tr_tensor.c).

Recomputes, using the SAME real weights/image and the unified RTL-verified
model (tools/infra/tr_math_hw.py -- not a hand-ported approximation), the
values the firmware should print for block 0, one token:

  x_in[token]        pre-RMSNorm block input (patch-embed -> +CLS/pos)
  X_norm[token]       post pre-attention RMSNorm
  K_buf[token]        post K-projection (W_K[0])
  V_buf[token]        post V-projection (W_V[0])
  Q_h_s[token] head0  post Q-projection, head 0 only (matches the firmware's
                      scalar-fallback dump, which is per-head)
  head_out[token]     post attention, all heads concatenated (pre O-proj)
  x[token] (pre-FFN)  post O-projection + residual, pre-FFN-RMSNorm
  x_out[token]        post full block 0 (attention + O-proj + FFN + both
                      residuals) -- the architectural regression check

Compare this script's output against the firmware's [DEEPDBG] lines from a
sim run built with -DTR_DEEP_DEBUG -DTR_SCALAR_FALLBACK (see
docs/apps/vit_inference.md). A mismatch pinpoints exactly which stage the
firmware's DDR-streaming integration first diverges from the verified model.

Usage:
  python3 tools/scripts/vit_tiny/deep_debug_reference.py --image photo.jpg --token 1
"""
import argparse, os, sys
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import (VitTinyWeights, VitTinyScales, VIT_TINY_CFG,
                             preprocess, extract_patches, patch_input_scale)
from infra.tr_math_hw import rmsnorm_hw_batch
from infra.quant import matmul_q, matmul_gelu_q, saturating_add
from models.flash_attn import FlashAttnCfg, flash_attn_query
from models.vit_block import VitBlockCfg, VitBlockWeights, forward as vit_block_forward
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True, help="the SAME image image_hex.txt was generated from")
    ap.add_argument("--token", type=int, default=1, help="token index (default 1 = first patch; 0 = CLS)")
    args = ap.parse_args()

    w8 = _load_weights("weights_int8")
    sc = _scales_from_table()
    scale_x = patch_input_scale()
    cfg = VIT_TINY_CFG
    head_dim = cfg.dim // cfg.n_heads

    img = _load_image(args.image)
    patches = extract_patches(preprocess(img))
    patch_i8 = np.clip(np.round(patches / scale_x), -127, 127).astype(np.int8)

    # Patch embedding: INT8xINT8 matmul + requant per token (matches
    # tr_matmul_ddr(DDR_ADDR_W_PATCH,...) called once per token in the firmware).
    x_p = np.stack([matmul_q(w8.W_patch, patch_i8[t], sc.patch_mult, sc.patch_shift)
                    for t in range(patch_i8.shape[0])])
    x = np.vstack([w8.cls_token.astype(np.int8)[None], x_p]).astype(np.int32) + w8.pos_embed.astype(np.int8)
    x = np.clip(x, -128, 127).astype(np.int8)   # (197, dim) -- block 0's input

    tok = args.token
    x_in = x[tok]
    X_norm = rmsnorm_hw_batch(x_in)
    K_tok = matmul_q(w8.W_K[0], X_norm, sc.proj_mult[0], sc.proj_shift[0])
    V_tok = matmul_q(w8.W_V[0], X_norm, sc.proj_mult[0], sc.proj_shift[0])
    Q_h0 = matmul_q(w8.W_Q[0][0:head_dim, :], X_norm, sc.proj_mult[0], sc.proj_shift[0])

    # Manually replicate the scalar-fallback path (matches tr_tensor.c's
    # TR_USE_HW_MATMUL #else branch) through attention + O-proj + residual, so
    # we can dump the same intermediate stages the firmware's [DEEPDBG] prints
    # (bisects a mismatch between attention/O-proj vs. the FFN stage).
    X_norm_all = np.stack([rmsnorm_hw_batch(x[s]) for s in range(cfg.seq_len)])
    K_all = np.stack([matmul_q(w8.W_K[0], X_norm_all[s], sc.proj_mult[0], sc.proj_shift[0])
                       for s in range(cfg.seq_len)])
    V_all = np.stack([matmul_q(w8.W_V[0], X_norm_all[s], sc.proj_mult[0], sc.proj_shift[0])
                       for s in range(cfg.seq_len)])
    Q_tok_all_heads = matmul_q(w8.W_Q[0], X_norm_all[tok], sc.proj_mult[0], sc.proj_shift[0])

    fa_cfg = FlashAttnCfg(seq_len=cfg.seq_len, head_dim=head_dim,
                          score_mult=sc.score_mult[0], score_shift=sc.score_shift[0],
                          attn_mult=sc.attn_mult[0], attn_shift=sc.attn_shift[0])
    head_out = np.zeros(cfg.dim, dtype=np.int8)
    for h in range(cfg.n_heads):
        hb, he = h * head_dim, (h + 1) * head_dim
        K_h, V_h_T = K_all[:, hb:he], V_all[:, hb:he].T
        head_out[hb:he] = flash_attn_query(Q_tok_all_heads[hb:he], K_h, V_h_T, fa_cfg)

    oproj = matmul_q(w8.W_O[0], head_out, sc.oproj_mult[0], sc.oproj_shift[0])
    x_pre_ffn = saturating_add(x_in, oproj)

    # FFN stage, same primitives as vit_block.forward() -- bisects gate/GELU
    # vs. down-proj if x_out still mismatches downstream of x_pre_ffn.
    xn_pre_ffn = rmsnorm_hw_batch(x_pre_ffn)
    ffn_h = matmul_gelu_q(w8.W_gate[0], xn_pre_ffn, sc.ffn_gate_mult[0], sc.ffn_gate_shift[0])
    ffn_out = matmul_q(w8.W_down[0], ffn_h, sc.ffn_down_mult[0], sc.ffn_down_shift[0])

    # Full block 0 forward (attention over all tokens + O-proj + FFN), matching
    # the firmware's tr_vit_block_ddr end-to-end (no early return) — this is
    # the architectural regression check: bit-exact x_out[token] means every
    # stage (RMSNorm, Q/K/V-proj, flash attention, O-proj, GELU FFN, residuals)
    # integrates correctly against the RTL-verified primitives.
    block_cfg = VitBlockCfg(
        seq_len=cfg.seq_len, dim=cfg.dim, n_heads=cfg.n_heads, ffn_dim=cfg.ffn_dim,
        proj_mult=sc.proj_mult[0], proj_shift=sc.proj_shift[0],
        score_mult=sc.score_mult[0], score_shift=sc.score_shift[0],
        attn_mult=sc.attn_mult[0], attn_shift=sc.attn_shift[0],
        oproj_mult=sc.oproj_mult[0], oproj_shift=sc.oproj_shift[0],
        ffn_gate_mult=sc.ffn_gate_mult[0], ffn_gate_shift=sc.ffn_gate_shift[0],
        ffn_down_mult=sc.ffn_down_mult[0], ffn_down_shift=sc.ffn_down_shift[0],
    )
    block_weights = VitBlockWeights(
        W_Q=w8.W_Q[0], W_K=w8.W_K[0], W_V=w8.W_V[0], W_O=w8.W_O[0],
        W_gate=w8.W_gate[0], W_down=w8.W_down[0],
    )
    x_out = vit_block_forward(x, block_weights, block_cfg)[tok]

    print(f"=== deep_debug_reference: block 0, token {tok}, dim={cfg.dim} ===")
    _dump("x_in[token]  (pre-RMSNorm)", x_in)
    _dump("X_norm[token] (post-RMSNorm)", X_norm)
    _dump("K_buf[token] (post K-proj)", K_tok)
    _dump("V_buf[token] (post V-proj)", V_tok)
    _dump("Q_h_s[token] head0 (post Q-proj)", Q_h0)
    _dump("head_out[token] (post attention, all heads)", head_out)
    _dump("x[token] (post O-proj+residual, pre-FFN)", x_pre_ffn)
    _dump("xn_pre_ffn[token] (post pre-FFN RMSNorm)", xn_pre_ffn)
    _dump("ffn_h[token] (post gate GELU)", ffn_h)
    _dump("ffn_out[token] (post down-proj, pre-residual)", ffn_out)
    _dump("x_out[token] (post block: attn+oproj+ffn)", x_out)


if __name__ == "__main__":
    main()