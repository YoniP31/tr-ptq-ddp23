#!/usr/bin/env python3
"""Operator-level check of the rounding in the RMSNorm apply (frozen design, vpu_ops.HW): error of the 12-bit Q5.7 output code against the exact
x / rms * 128 for rounded and floored shifts, on random heavy-tailed rows of 2048 codes. Prints the RMS error and the mean bias in LSB of the output code,
and the mean error of the inverse-rms register against the ideal value.

Usage: python3 rms_round_check.py
"""
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import models.vpu_ops as O  # noqa: E402

K = O.HW
rng = np.random.default_rng(3)
so = O.FW + K.rms_inv_bits + 4 - K.rms_out_frac
lim = 1 << (K.rms_out_bits - 1)
err = {"round": [], "floor": []}; bias = {"round": [], "floor": []}; invb = []
for _ in range(300):
    n = 2048
    x = np.clip(np.round(rng.standard_t(4, n) * rng.choice([4, 10, 25])), -128, 127).astype(np.int64)
    if np.abs(x).max() == 0:
        continue
    xs = np.round(x / (np.abs(x).max() / 127)).astype(np.int64)
    inv = O.rms_trace(xs, K)["inv"]
    ex = xs / np.sqrt(np.mean(xs.astype(float) ** 2)) * (1 << K.rms_out_frac)
    for m, rn in (("round", 1 << (so - 1)), ("floor", 0)):
        e = np.clip((xs * inv + rn) >> so, -lim, lim - 1) - np.clip(ex, -lim, lim - 1)
        err[m].append(np.sqrt(np.mean(e ** 2))); bias[m].append(e.mean())
    invb.append(inv / ((1 << (O.FW + K.rms_inv_bits)) * 16 / np.sqrt(np.mean(xs.astype(float) ** 2))) - 1)
for m in err:
    print(f"{m:5}: RMS error {np.mean(err[m]):.3f} LSB (Q5.7), mean bias {np.mean(bias[m]):+.3f} LSB")
print(f"inverse-rms register against the ideal: mean {100 * np.mean(invb):+.3f}%")
