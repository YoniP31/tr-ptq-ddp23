#!/usr/bin/env python3
"""Table of the ln-to-exp interface study (ablate_ppl.py --variants smq, once with tables_hw.npz and once with tables_hw_sm_q46.npz).

Usage: sm_q46_report.py <label>=<dir_q44>,<dir_q46> [...]     (markdown to stdout)
Rows a/b: attention alone (RMSNorm, SwiGLU exact) at Q4.4 / Q4.6; c/d: whole path at Q4.4 / Q4.6; each against R0 (the all-exact dataflow of
the Q4.4 run) with the paired standard error over windows (the same statistic as scale_report.py), and the paired differences b - a and d - c
(per-window mean nll differences; significant when |change| > 2 SE).
"""
import os
import sys

import numpy as np

R0, ATT, WHOLE = "rms-exact_swiglu-exact_attn-fp", "rms-exact_swiglu-exact_attn-hw", "rms-hw_swiglu-hw_attn-hw"


def load(d, v):
    return np.load(os.path.join(d, f"nll_{v}.npy")).astype(np.float64)


def stat(x, ref):
    dm = x.mean() - ref.mean()
    dw = x.mean(1) - ref.mean(1)
    return 100 * (np.exp(dm) - 1), 100 * dw.std(ddof=1) / np.sqrt(len(dw))


def main():
    for arg in sys.argv[1:]:
        label, dirs = arg.split("=", 1)
        d44, d46 = dirs.split(",")
        r0, r0b = load(d44, R0), load(d46, R0)
        a, b, c, d = load(d44, ATT), load(d46, ATT), load(d44, WHOLE), load(d46, WHOLE)
        W, N = r0.shape
        print(f"\n{label}: {W} windows, {W * N} scored tokens, R0 perplexity {np.exp(r0.mean()):.3f}"
              f" (R0 of the Q4.6 run identical: {np.array_equal(r0, r0b)})\n")
        print("| Row | Variant | Perplexity | vs R0 (%) | +-SE (%) |")
        print("|---|---|---|---|---|")
        for k, nm, x in (("a", "attention alone, Q4.4 (frozen)", a), ("b", "attention alone, Q4.6", b),
                         ("c", "whole path, Q4.4 (frozen)", c), ("d", "whole path, Q4.6", d)):
            m, se = stat(x, r0)
            print(f"| {k} | {nm} | {np.exp(x.mean()):.3f} | {m:+.2f} | {se:.2f} |")
        print("\n| Paired difference | Change (%) | +-SE (%) | Significant |")
        print("|---|---|---|---|")
        for nm, x, y in (("b - a (attention alone)", b, a), ("d - c (whole path)", d, c)):
            m, se = stat(x, y)
            print(f"| {nm} | {m:+.3f} | {se:.3f} | {'yes' if abs(m) > 2 * se else 'no'} |")


if __name__ == "__main__":
    main()
