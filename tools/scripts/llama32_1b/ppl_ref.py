#!/usr/bin/env python3
"""Reference perplexities on the windows of ppl_prepare.py, all windows batched layer by layer.

  fp16   the unquantized checkpoint (CKPT_FP16, float32 arithmetic)
  w8a8   the production W8A8 checkpoint with its own exact math: int8 weights, dynamic per-token int8 activations, exact RMSNorm and
         SiLU, float attention, float tied LM head (what the hardware approximations are measured against)

Scored tokens: ids[2..N-1] of every window from the hidden states at positions 1..N-2, like llama_host --ppl.
Usage: python3 tools/scripts/llama32_1b/ppl_ref.py fp16|w8a8 [n_windows] [windows_file]
Output: tools/data/llama32_1b/ppl/<mode>_nll.npy  (float64 [n_windows, N-2]); with a windows_file <mode>_nll_<windows_file stem>.npy
"""
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import torch  # noqa: E402
from safetensors import safe_open  # noqa: E402
import models.llama32_1b as M  # noqa: E402

D = os.path.join(ROOT, "tools", "data", "llama32_1b", "ppl")
f32 = np.float32


def rms(x, g):
    x64 = x.astype(np.float64)
    r = np.sqrt((x64 ** 2).mean(axis=-1, keepdims=True) + M.RMS_EPS)
    return ((x64 / r) * g).astype(f32)


def rope_apply(t, cos, sin):                      # t: (W, S, heads, D)
    h = t.shape[-1] // 2
    rot = np.concatenate([-t[..., h:], t[..., :h]], axis=-1)
    return t * cos[None, :, None, :] + rot * sin[None, :, None, :]


def attention(q, k, v):                           # (W,S,H,D), (W,S,Hkv,D)
    W, S, H, Dh = q.shape
    g = H // k.shape[2]
    k = np.repeat(k, g, axis=2); v = np.repeat(v, g, axis=2)
    out = np.empty_like(q)
    mask = np.triu(np.ones((S, S), dtype=bool), 1)
    for w in range(W):
        sc = np.einsum("shd,thd->hst", q[w], k[w]) / np.sqrt(Dh).astype(f32)
        sc[:, mask] = -np.inf
        sc -= sc.max(axis=-1, keepdims=True)
        p = np.exp(sc); p /= p.sum(axis=-1, keepdims=True)
        out[w] = np.einsum("hst,thd->shd", p, v[w])
    return out


def lin_fp(x, W):
    return x @ W.T.astype(f32)


def lin_w8a8(x, W8, ws):
    s = np.abs(x).max(axis=-1, keepdims=True) / f32(127.0)
    s = np.where(s == 0, f32(1.0), s)
    x8 = np.clip(np.round(x / s), -128, 127)
    acc = x8.astype(np.float64) @ W8.T.astype(np.float64)
    return (acc * s.astype(np.float64) * ws.astype(np.float64)).astype(f32)


def main():
    mode = sys.argv[1]
    wfile = sys.argv[3] if len(sys.argv) > 3 else "windows.npy"
    win = np.load(os.path.join(D, wfile))
    if len(sys.argv) > 2:
        win = win[:int(sys.argv[2])]
    W, N = win.shape
    ckpt = M.CKPT_FP16 if mode == "fp16" else M.CKPT_W8A8
    with safe_open(os.path.join(ckpt, "model.safetensors"), framework="pt") as f:
        embed = f.get_tensor("model.embed_tokens.weight").to(torch.float32).numpy()
        fnorm = f.get_tensor("model.norm.weight").to(torch.float32).numpy()
    x = embed[win].astype(f32)                                    # (W, N, hidden)
    inv = M.compute_llama3_inv_freq(); cos, sin = M.rope_cos_sin(np.arange(N), inv); cos, sin = cos.astype(f32), sin.astype(f32)
    t0 = time.time()
    for L in range(M.N_LAYERS):
        if mode == "fp16":
            w = M.load_layer_weights(L, M.CKPT_FP16)
            lin = lambda xx, name: lin_fp(xx, w[name].astype(f32))
            g1, g2 = w["ln1"].astype(f32), w["ln2"].astype(f32)
        else:
            w = M.load_w8a8_layer_weights(L)
            lin = lambda xx, name: lin_w8a8(xx, w[name + "_i8"], w[name + "_scale"])
            g1, g2 = w["ln1"], w["ln2"]
        nm = ("Wq", "Wk", "Wv", "Wo", "Wgate", "Wup", "Wdown")
        xn = rms(x, g1)
        q = lin(xn, nm[0]).reshape(W, N, M.N_HEADS, M.HEAD_DIM); k = lin(xn, nm[1]).reshape(W, N, M.N_KV_HEADS, M.HEAD_DIM)
        v = lin(xn, nm[2]).reshape(W, N, M.N_KV_HEADS, M.HEAD_DIM)
        a = attention(rope_apply(q, cos, sin).astype(f32), rope_apply(k, cos, sin).astype(f32), v)
        x = x + lin(a.reshape(W, N, -1), nm[3])
        xn = rms(x, g2)
        gate, up = lin(xn, nm[4]), lin(xn, nm[5])
        x = x + lin((gate / (1.0 + np.exp(-gate))).astype(f32) * up, nm[6])
        print(f"layer {L} done ({time.time() - t0:.0f} s)", flush=True)
    xn = rms(x[:, 1:N - 1], fnorm).reshape(-1, x.shape[-1])         # positions 1..N-2
    tgt = win[:, 2:N].reshape(-1)
    nll = np.empty(len(tgt), dtype=np.float64)
    Et = embed.T.astype(f32)
    for i0 in range(0, len(tgt), 256):
        lg = (xn[i0:i0 + 256] @ Et).astype(np.float64)
        m = lg.max(axis=1)
        nll[i0:i0 + 256] = m + np.log(np.exp(lg - m[:, None]).sum(axis=1)) - lg[np.arange(len(lg)), tgt[i0:i0 + 256]]
    nll = nll.reshape(W, N - 2)
    np.save(os.path.join(D, f"{mode}_nll.npy" if wfile == "windows.npy" else f"{mode}_nll_{os.path.splitext(wfile)[0]}.npy"), nll)
    print(f"{mode}: mean nll {nll.mean():.4f}  ppl {np.exp(nll.mean()):.3f}  ({W} windows, {nll.size} tokens)")


if __name__ == "__main__":
    main()
