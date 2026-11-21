#!/usr/bin/env python3
"""Static attention scales and BOS K/V entries of the firmware flow for any model image (the generic form of llama32_1b/calibrate_fw.py), on the GPU
with fw_torch.Model.

  q_scale[L,H], k_scale[L,Hkv], v_scale[L,Hkv]   margin * max|.| / 127 per head over the post-RoPE activations of the calibration windows, through the
                                                  all-exact dataflow (exact RMSNorm, SwiGLU and float attention; position 0 is the exact float BOS K/V)
  bos_k, bos_v  int8 [L,Hkv,D]                    K/V of the context-free BOS token from the exact float path, quantized with k_scale / v_scale

The calibration windows must not overlap the evaluation windows (windows_cal100.npy = test-split windows 300..399; the evaluation set is windows 0..299).
Usage: calib_scales.py --fw DIR --tables FILE --windows FILE --n 32 --out scales.npz [--margin 1.25] [--device cuda] [--batch 4] [--stream]
Then: export_image.py patch --out DIR --scales scales.npz
"""
import argparse
import os
import sys

import numpy as np
import torch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "models"))
import fw_torch as T  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fw", required=True); ap.add_argument("--tables", required=True); ap.add_argument("--windows", required=True)
    ap.add_argument("--n", type=int, default=32); ap.add_argument("--out", required=True); ap.add_argument("--margin", type=float, default=1.25)
    ap.add_argument("--device", default="cuda"); ap.add_argument("--batch", type=int, default=4); ap.add_argument("--stream", action="store_true")
    a = ap.parse_args()
    win = np.load(a.windows).astype(np.int64)[:a.n]
    m = T.Model(a.fw, a.tables, a.device, stream=a.stream)
    bos = int(win[0, 0])
    kf, vf = m.bos_kv(bos)                                                    # float K/V of BOS per layer (L, Hkv, D)
    for L in range(m.nl):                                                      # exact float BOS for the calibration pass (scale 1)
        ly = m.layers[L]
        ly["bos_k"], ly["bos_v"] = torch.from_numpy(kf[L]), torch.from_numpy(vf[L])
        ly["kscale"] = torch.ones_like(ly["kscale"]); ly["vscale"] = torch.ones_like(ly["vscale"])
        if not a.stream:
            ly["bos_k"], ly["bos_v"] = ly["bos_k"].to(a.device), ly["bos_v"].to(a.device)
    m.cap = {}
    m.nll_all(torch.from_numpy(win), T.Ops("exact", "exact", "fp"), a.batch, log=lambda L: print(f"layer {L}", flush=True), head=False)
    f32 = np.float32
    qs = np.stack([m.cap[L][0].cpu().numpy() for L in range(m.nl)]); ks = np.stack([m.cap[L][1].cpu().numpy() for L in range(m.nl)])
    vs = np.stack([m.cap[L][2].cpu().numpy() for L in range(m.nl)])
    sc = lambda x: np.where(x > 0, x * a.margin / 127.0, 1.0 / 127.0).astype(f32)
    qs, ks, vs = sc(qs), sc(ks), sc(vs)
    ra = lambda x: np.trunc(np.where(x >= 0, x + 0.5, x - 0.5))
    bkc, bvc = ra(kf / ks[:, :, None]), ra(vf / vs[:, :, None])
    print(f"BOS codes out of range: k {int((np.abs(bkc) > 127).sum())} v {int((np.abs(bvc) > 127).sum())} (max |k| {np.abs(bkc).max():.0f}, |v| {np.abs(bvc).max():.0f})")
    for L in range(m.nl):
        print(f"layer {L:2d}: q_scale {qs[L].min():.3f}..{qs[L].max():.3f}  k {ks[L].min():.3f}..{ks[L].max():.3f}  v {vs[L].min():.4f}..{vs[L].max():.4f}")
    np.savez(a.out, q_scale=qs, k_scale=ks, v_scale=vs, bos_k=np.clip(bkc, -128, 127).astype(np.int8), bos_v=np.clip(bvc, -128, 127).astype(np.int8),
             margin=np.array(a.margin), windows=np.array(len(win)))
    print("wrote", a.out)


if __name__ == "__main__":
    main()
