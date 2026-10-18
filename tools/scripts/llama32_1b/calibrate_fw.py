#!/usr/bin/env python3
"""Static activation scales and BOS K/V entries for the firmware flow (tools/models/layer_fw.py).

  q_scale[L, 32], k_scale[L, 8], v_scale[L, 8]  per-head symmetric int8 scales = margin * max|.| / 127 over the captured activations
                                                (post-RoPE q/k, v; tools/data/llama32_1b/cache/acts.pkl from gather_activations.py)
  bos_k[L, 8, 64], bos_v[L, 8, 64]              int8 K/V of the context-free BOS token at position 0, from the exact float path: the VPU
                                                RMSNorm does not handle its massive-activation residual (llama32_1b.EXACT_TOKEN_IDS), so the
                                                firmware loads these instead of computing position 0.

The margin (default 1.25) removes clipping on held-out prompts at no measurable accuracy cost (layer error 0.0951 to 0.0958 for margins 1.0
to 1.5 at layer 8, 0.151 to 0.154 at layer 15). BOS q, k and v are smaller than other tokens', so they do not distort the scales.

Usage: python3 tools/scripts/llama32_1b/calibrate_fw.py [margin]
Output: tools/data/llama32_1b/fw_scales.npz
"""
import os
import pickle
import sys

import numpy as np
import torch
from safetensors import safe_open

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import models.layer_fw as LF  # noqa: E402
import models.llama32_1b as M  # noqa: E402
from models.vpu_softmax_attn import attention_exact_fast  # noqa: E402

CACHE = os.path.join(ROOT, "tools", "data", "llama32_1b", "cache", "acts.pkl")
OUT = os.path.join(ROOT, "tools", "data", "llama32_1b", "fw_scales.npz")
f32 = np.float32


def main():
    margin = float(sys.argv[1]) if len(sys.argv) > 1 else 1.25
    acts = pickle.load(open(CACHE, "rb"))
    nl = M.N_LAYERS
    qs, ks, vs = np.zeros((nl, M.N_HEADS), f32), np.zeros((nl, M.N_KV_HEADS), f32), np.zeros((nl, M.N_KV_HEADS), f32)
    for L in range(nl):
        for name, dst in (("q", qs), ("k", ks), ("v", vs)):
            m = np.max([np.abs(a["layers"][L][name]).max(axis=(0, 2)) for a in acts], axis=0)
            dst[L] = (m * margin / 127.0).astype(f32)
    # BOS through the exact float path, layer by layer
    with safe_open(os.path.join(M.CKPT_W8A8, "model.safetensors"), framework="pt") as f:
        embed = f.get_tensor("model.embed_tokens.weight").to(torch.float32).numpy()
    x = embed[[M.BOS_TOKEN_ID]]
    inv = M.compute_llama3_inv_freq(); cos, sin = M.rope_cos_sin(np.arange(1), inv)
    bk = np.zeros((nl, M.N_KV_HEADS, M.HEAD_DIM), np.int8); bv = np.zeros_like(bk)
    for L in range(nl):
        w = M.load_w8a8_layer_weights(L); cap = {}

        def grab(q, k, v, _c=cap):
            _c.update(k=k.astype(np.float64), v=v.astype(np.float64))
            return attention_exact_fast(q, k, v)
        x = M.transformer_block_w8a8_hw(x, [M.BOS_TOKEN_ID], w, exact_rmsnorm=True, exact_silu=True, attn_fn=grab)
        bk[L] = np.clip(LF.round_away(cap["k"][0].astype(f32) / ks[L][:, None]), -128, 127).astype(np.int8)
        bv[L] = np.clip(LF.round_away(cap["v"][0].astype(f32) / vs[L][:, None]), -128, 127).astype(np.int8)
        print(f"layer {L:2d}: q_scale {qs[L].min():.3f}..{qs[L].max():.3f}  k {ks[L].min():.3f}..{ks[L].max():.3f}  v {vs[L].min():.4f}..{vs[L].max():.4f}", flush=True)
    np.savez(OUT, q_scale=qs, k_scale=ks, v_scale=vs, bos_k=bk, bos_v=bv, margin=np.array(margin))
    print("wrote", OUT)


if __name__ == "__main__":
    main()
