#!/usr/bin/env python3
"""Accuracy of the hardware inverse-rms register: ratio inv / inv_ideal (inv_ideal = 2^(FW+b) * 16 / rms of the int8 codes) for every
RMSNorm row of the windows, by norm site and by the mean-square register mk (the table index). A ratio of 1 is exact; the register's error is
a per-row scale error that the next linear layer cannot cancel.
Usage: python diag_rms.py --fw DIR --tables FILE --windows FILE [--n 12] [--device cuda]
"""
import argparse, os, sys
import numpy as np, torch
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "models"))
import fw_torch as T

ap = argparse.ArgumentParser()
ap.add_argument("--fw", required=True); ap.add_argument("--tables", required=True); ap.add_argument("--windows", required=True)
ap.add_argument("--n", type=int, default=12); ap.add_argument("--device", default="cuda")
a = ap.parse_args()
win = torch.from_numpy(np.load(a.windows).astype(np.int64)[:a.n])
m = T.Model(a.fw, a.tables, a.device)
m.diag = []
m.hidden_states(win, T.Ops("hw", "hw", "fp"))
mk = np.concatenate([d[1] for d in m.diag]); r = np.concatenate([d[2] for d in m.diag])
site = np.concatenate([np.full(len(d[1]), d[0][1] == "ln1") for d in m.diag])
print(f"{len(r)} RMSNorm rows, k = {m.knobs['rms_k']}: |ratio-1|  median {np.median(np.abs(r - 1)):.4f}  p90 {np.percentile(np.abs(r - 1), 90):.4f}  p99 {np.percentile(np.abs(r - 1), 99):.4f}  max {np.abs(r - 1).max():.3f}")
print(f"{'mk range':>14} {'rows %':>7} {'median |e|':>11} {'p90 |e|':>9} {'mean ratio':>11}")
edges = [0, 1, 2, 4, 8, 16, 32, 64, 128, 256, 1024, 4096, 65536]
for lo, hi in zip(edges[:-1], edges[1:]):
    sel = (mk >= lo) & (mk < hi)
    if sel.sum():
        e = np.abs(r[sel] - 1)
        print(f"{lo:>6}..{hi:<6} {100 * sel.mean():7.2f} {np.median(e):11.4f} {np.percentile(e, 90):9.4f} {r[sel].mean():11.4f}")
by = {}
for d in m.diag:
    by.setdefault(d[0], []).append(np.abs(d[2] - 1))
print("median |ratio-1| by layer (ln1, ln2):")
for L in range(m.nl):
    print(f"  L{L:2d}  " + "  ".join(f"{np.median(np.concatenate(by[(L, s)])):.4f}" for s in ("ln1", "ln2")))
