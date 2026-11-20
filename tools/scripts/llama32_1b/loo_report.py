#!/usr/bin/env python3
"""Tables of the leave-one-out study (ablate_ppl.py --variants loo+loo_app) from the per-variant nll arrays.

Usage: python3 loo_report.py <out_dir> [markdown_file] [skip2048_dir]
For every row: perplexity, change against the all-exact dataflow (R0) and against the frozen design (R1), and the paired standard error of the
change (per-window mean nll differences over the same windows; the tokens of a window are correlated, so the window is the sample). A change is
called significant when it exceeds twice its standard error.
"""
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "..", "..", "models"))
import ablate_ppl as A  # noqa: E402
import fw_torch as T  # noqa: E402

MAIN = ["R1 frozen design (all parts on)",
        "1a mantissa fit: 1 linear segment instead of 2 (softmax ln)",
        "2a rounded shifts: floor at all four sites",
        "3b row gain: static per-layer exponent (median of calibration windows)",
        "4a 12-bit codes: RMSNorm output 8 bit (Q4.4)",
        "4b 12-bit codes: SwiGLU output 8 bit",
        "4c 12-bit codes: both 8 bit",
        "5b 12-bit silu: 8-bit silu",
        "6 reciprocal-sqrt unit: ideal ln/exp route, 4 fractional bits (`rlnf4`)",
        "7 masked-tile skip off",
        "R2 all of the above removed together (1a, 2a, 3b, 4a+4b, 5b, 6, 7)"]
APP = ["2b rounded shifts: mean shift floor (RMSNorm)",
       "2c rounded shifts: RMSNorm apply floor",
       "2d rounded shifts: silu floor",
       "2e rounded shifts: SwiGLU apply floor",
       "5a 12-bit silu: wide silu (no truncation), sufficiency check"]


IN = ["R2 all parts removed", "R2 + 1a mantissa fit restored", "R2 + 2a rounded shifts restored", "R2 + 3b dynamic row gain restored",
      "R2 + 4 12-bit codes restored (static gain recalibrated)", "R2 + 5b 12-bit silu restored", "R2 + 6 reciprocal-sqrt unit restored", "R2 + 7 tile skip restored"]


def load(d, ops):
    f = os.path.join(d, f"nll_{ops.tag()}.npy")
    return np.load(f) if os.path.exists(f) else None


def stats(x, ref):
    dm = x.mean() - ref.mean()
    dw = x.mean(1) - ref.mean(1)
    return 100 * (np.exp(dm) - 1), 100 * dw.std(ddof=1) / np.sqrt(len(dw))


def table(d, labels, ops_list, r0, r1):
    rows = ["| Row | Perplexity | vs R0 (%) | vs R1 (%) | +-SE (%) | Significant |", "|---|---|---|---|---|---|"]
    res = {}
    for lab, ops in zip(labels, ops_list):
        x = load(d, ops)
        if x is None:
            rows.append(f"| {lab} | missing | | | | |"); continue
        c0, _ = stats(x, r0); c1, se = stats(x, r1)
        res[lab] = c1
        rows.append(f"| {lab} | {np.exp(x.mean()):.3f} | {c0:+.2f} | {c1:+.2f} | {se:.2f} | {'yes' if abs(c1) > 2 * se else 'no'} |")
    return rows, res


def main():
    d = sys.argv[1]
    base = T.Ops("exact", "exact", "fp")
    r0 = load(d, base)
    loo, app = A.variants("loo"), A.variants("loo_app")
    r1 = load(d, loo[0])
    out = [f"Windows: {r0.shape[0]} of 256 tokens, {r0.size} scored tokens. R0 (all exact) perplexity {np.exp(r0.mean()):.3f}.", ""]
    t, res = table(d, MAIN, loo, r0, r1)
    out += ["Main table (one part removed per row, everything else as frozen):", ""] + t + [""]
    t2, _ = table(d, APP, app, r0, r1)
    gain = A.variants("loo_gain")
    t3, _ = table(d, ["R1 frozen design (dynamic gain)", "3b static gain, median exponent", "3b static gain, 5th-percentile exponent", "3b static gain, per-layer minimum exponent"], gain, r0, r1)
    if any("missing" not in r for r in t3[2:]):
        out += ["Row 3b against the calibration percentile (static gain; the smallest cost is the conservative contribution of the dynamic gain):", ""] + t3 + [""]
    out += ["Appendix rows (per-site rounding and the silu sufficiency check):", ""] + t2 + [""]
    singles = [res.get(MAIN[i]) for i in (1, 2, 3, 6, 7, 8, 9)]                      # 1a, 2a, 3b, 4c, 5b, 6, 7
    if all(v is not None for v in singles) and res.get(MAIN[10]) is not None:
        s = sum(singles)
        out.append(f"Interaction: R2 vs R1 is {res[MAIN[10]]:+.2f}%, the sum of the single removals (1a, 2a, 3b, 4c, 5b, 6, 7) is {s:+.2f}% (ratio {res[MAIN[10]] / s:.2f}).")
    ins = A.variants("loo_in")
    if load(d, ins[0]) is not None:
        r2 = load(d, ins[0])
        rows = ["| Row | Perplexity | vs R0 (%) | vs R1 (%) | gain over R2 (%) | +-SE (%) |", "|---|---|---|---|---|---|"]
        for lab, ops in zip(IN, ins):
            x = load(d, ops)
            if x is None:
                rows.append(f"| {lab} | missing | | | | |"); continue
            c0, _ = stats(x, r0); c1, _ = stats(x, r1); c2, se = stats(x, r2)
            rows.append(f"| {lab} | {np.exp(x.mean()):.3f} | {c0:+.2f} | {c1:+.2f} | {c2:+.2f} | {se:.2f} |")
        out += ["Leave-one-in (R2 with one part restored, everything else removed):", ""] + rows + [""]
    if len(sys.argv) > 3:
        sd = sys.argv[3]
        sk = A.variants("skip2048")
        e0, a1, a2 = load(sd, base), load(sd, sk[0]), load(sd, sk[1])
        rows = ["| Row | Perplexity | vs R0 (%) | per-window nll change (4 windows) |", "|---|---|---|---|"]
        for lab, x in (("R0 all exact", e0), ("R1 frozen design (tile skip on)", a1), ("7 tile skip off", a2)):
            rows.append(f"| {lab} | {np.exp(x.mean()):.3f} | {100 * (np.exp(x.mean() - e0.mean()) - 1):+.2f} | " + ", ".join(f"{v:+.3f}" for v in (x.mean(1) - a1.mean(1))) + " |")
        out += [f"Masked-tile skip at long context: {e0.shape[0]} windows of 2048 tokens, {e0.size} scored tokens:", ""] + rows + [""]
    txt = "\n".join(out)
    print(txt)
    if len(sys.argv) > 2:
        open(sys.argv[2], "w").write(txt + "\n")


if __name__ == "__main__":
    main()
