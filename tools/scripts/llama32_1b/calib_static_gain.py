#!/usr/bin/env python3
"""Static SwiGLU row gain for the leave-one-out study: the median over calibration windows of the dynamic row-gain exponent e of the frozen design, per layer.
The calibration windows must not overlap the evaluation windows (windows_cal100.npy = test-split windows 300..399, the evaluation set is windows 0..299).

Usage: python calib_static_gain.py --fw DIR --tables FILE --windows FILE --out e.npy [--device cuda] [--batch 6] [--ko key=json ...]
--ko calibrates under knob overrides (the gain exponent depends on the SwiGLU code width: calibrate under the knobs of the design that will use it).
Output: int64 [layers] (np.save); also prints the per-layer quartiles of e.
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
    ap.add_argument("--ko", action="append", default=[]); ap.add_argument("--pct", type=float, default=50.0, help="percentile of e over the calibration windows (50 = median, 0 = minimum, 5 = low percentile that rarely saturates)")
    ap.add_argument("--out", required=True); ap.add_argument("--device", default="cuda"); ap.add_argument("--batch", type=int, default=6)
    a = ap.parse_args()
    win = np.load(a.windows).astype(np.int64)
    m = T.Model(a.fw, a.tables, a.device)
    m.rec_e = {L: [] for L in range(m.nl)}
    import json
    ops = T.Ops("hw", "hw", "hw", ko=tuple(sorted((k, json.loads(v)) for k, v in (kv.split("=", 1) for kv in a.ko))))
    for w0 in range(0, len(win), a.batch):
        m.nll(torch.from_numpy(win[w0:w0 + a.batch]), ops)
    e = np.zeros(m.nl, dtype=np.int64)
    for L in range(m.nl):
        v = torch.cat(m.rec_e[L]).numpy()
        e[L] = int(np.floor(np.percentile(v, a.pct)))
        print(f"layer {L:2d}: p{a.pct:g} {np.percentile(v, a.pct):5.1f} -> {e[L]:2d}   median {np.median(v):.0f}  quartiles {np.percentile(v, 25):.0f} / {np.percentile(v, 75):.0f}   min {v.min()} max {v.max()}")
    np.save(a.out, e)


if __name__ == "__main__":
    main()
