#!/usr/bin/env python3
"""Checks and operator-level error of the Q4.6 ln-to-exp softmax variant (export_tables_sm_q46.py), model only.

1. fw_torch with the frozen tables still reproduces the saved whole-path nll of the 300-window run (windows 0, 1) -> frozen path untouched.
2. fw_torch's attention with tables_hw_sm_q46.npz equals an independent numpy reference built from tile_q46 (random scores, one layer).
3. Operator level on the 1,500 attention-like tiles of the golden package (sm_tiles): error of the tile probabilities and of z against
   exact softmax / exact log-sum-exp, frozen Q4.4 against Q4.6 (in LSBs of Q0.8 for p, and in nats for z).
Usage: python3 tools/scripts/llama32_1b/sm_q46_check.py [device]
"""
import math
import os
import sys

import numpy as np
import torch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools", "models")); sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import fw_torch as T  # noqa: E402
import models.vpu_softmax_attn as VA  # noqa: E402
import export_tables_sm_q46 as Q  # noqa: E402

D1 = os.path.join(ROOT, "tools", "data", "llama32_1b")
FW, TB, TQ = os.path.join(D1, "fw"), os.path.join(D1, "golden", "tables_hw.npz"), os.path.join(D1, "golden", "tables_hw_sm_q46.npz")


def ref_attn_q46(code, valid, V8, vs, ln46):
    """numpy reference of the variant for one (head, query) row: tiles, CPU log-sum-exp with EXP64, P.V (as fw_torch)."""
    n = len(code)
    T_ = (n + 7) // 8
    c = np.full(T_ * 8, -128, np.int64); c[:n] = np.where(valid, code, -128)
    vm = np.zeros(T_ * 8, bool); vm[:n] = valid
    p = np.zeros(T_ * 8, np.int64); z = np.zeros(T_, np.int64); live = np.zeros(T_, bool)
    for t in range(T_):
        p[8 * t:8 * t + 8], z[t] = Q.tile_q46(c[8 * t:8 * t + 8], ln46)
        v = vm[8 * t:8 * t + 8]
        live[t] = v.any() and not np.all(np.where(v, c[8 * t:8 * t + 8] == -128, True))
    exp64 = np.array(T.EXP64, np.int64)
    zmax = z[live].max()
    Sc = max(int(exp64[np.clip(zmax - z[live], 0, 1023)].sum()), 1)
    L = Sc.bit_length() - 1
    m = (Sc >> (L - 6)) & 63 if L >= 6 else (Sc << (6 - L)) & 63
    lnq = (L - 16) * T.LN2_12 + T.LNM12[m]
    lse = zmax + ((lnq + 32) >> 6)
    resc = np.where(live, exp64[np.clip(lse - z, 0, 1023)], 0)
    pw = np.where(vm & np.repeat(live, 8), p * np.repeat(resc, 8), 0)[:n]
    y = (pw[:, None] * V8[:n].astype(np.int64)).sum(0)
    y = (y + (1 << 15)) >> 16
    return y.astype(np.float32) * np.float32(vs / 255.0)


def main():
    dev = sys.argv[1] if len(sys.argv) > 1 else "cpu"
    torch.set_grad_enabled(False)
    # 1. frozen path untouched
    win = torch.from_numpy(np.load(os.path.join(D1, "ppl", "windows_300.npy")).astype(np.int64)[:2])
    m = T.Model(FW, TB, dev)
    nll = np.asarray(m.nll_all(win.to(dev), T.Ops("hw", "hw", "hw"), 2))
    ref = np.load(os.path.join(D1, "ppl", "q66_1b_300", "nll_rms-hw_swiglu-hw_attn-hw.npy"))[:2]
    print(f"1. frozen whole path, windows 0-1, against the saved run: max |d nll| = {np.abs(nll - ref).max():.2e}")
    # 2. variant attention: fw_torch against the numpy reference
    mq = T.Model(FW, TQ, dev)
    ln46 = np.load(TQ, allow_pickle=True)["ln16"]
    rng = np.random.default_rng(0)
    Wc, S1, H, D, Hkv = 1, 40, mq.H, mq.D, mq.Hkv
    q8 = torch.from_numpy(rng.integers(-60, 61, (Wc, S1, H, D))).to(dev)
    K8 = torch.from_numpy(rng.integers(-60, 61, (Wc, S1 + 1, Hkv, D))).to(dev)
    V8 = torch.from_numpy(rng.integers(-127, 128, (Wc, S1 + 1, Hkv, D))).to(dev)
    o = mq._attn_int(0, q8, K8, V8, "hw").cpu().numpy()
    ly = mq.layers[0]
    g = H // Hkv
    smult, vsc = ly["smult"].reshape(Hkv, g).cpu().numpy(), ly["vscale"].cpu().numpy()
    worst = 0.0
    for qi in range(S1):
        for kh in range(Hkv):
            for gi in range(g):
                acc = (q8[0, qi, kh * g + gi].cpu().numpy().astype(np.int64)[None, :] * K8[0, :, kh].cpu().numpy().astype(np.int64)).sum(1)
                valid = np.arange(S1 + 1) <= qi + 1
                mx = acc[valid].max()
                code = np.clip(((acc - mx) * int(smult[kh, gi]) + (1 << 19)) >> 20, -128, 127)
                y = ref_attn_q46(code, valid, V8[0, :, kh].cpu().numpy(), float(vsc[kh]), ln46)
                worst = max(worst, float(np.abs(y - o[0, qi, kh * g + gi]).max()))
    print(f"2. variant attention, fw_torch against the numpy reference ({S1} queries x {H} heads): max |diff| = {worst:.3g}")
    # 3. operator level on the golden attention-like tiles
    d = np.load(os.path.join(D1, "golden", "golden_vectors.npz"), allow_pickle=True)
    tiles = d["sm_tiles"].astype(np.int64)
    p44, z44 = VA.softmax_hw_ex_vec(tiles.astype(np.int8), np.load(TB, allow_pickle=True)["ln16"])
    res = {"Q4.4": (p44.astype(np.int64), z44.astype(np.int64) / 16.0)}
    pz = [Q.tile_q46(t, ln46) for t in tiles]
    res["Q4.6"] = (np.stack([a for a, _ in pz]), np.array([b for _, b in pz]) / 64.0)
    x = tiles / 16.0
    ex = np.exp(x - x.max(1, keepdims=True)); pe = ex / ex.sum(1, keepdims=True) * 256.0
    ze = x.max(1) + np.log(np.exp(x - x.max(1, keepdims=True)).sum(1))
    print("3. operator level, 1,500 golden tiles (p in Q0.8 LSB, z in nats):")
    for k, (p, z) in res.items():
        ep, ez = p - pe, z - ze
        print(f"   {k}: p mean|err| {np.abs(ep).mean():.3f}, rms {np.sqrt((ep ** 2).mean()):.3f}, bias {ep.mean():+.3f}, max {np.abs(ep).max():.2f};"
              f" z mean|err| {np.abs(ez).mean():.4f}, bias {ez.mean():+.4f}, max {np.abs(ez).max():.4f}; sum p mean {p.sum(1).mean():.1f} (exact 256)")


if __name__ == "__main__":
    main()
