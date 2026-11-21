#!/usr/bin/env python3
"""Tables of the model-scale validation from the per-variant nll arrays written by ablate_ppl.py (--variants core, plus skip2048 for the long windows).

Usage: scale_report.py <name>=<out_dir> [<name>=<out_dir> ...]    (one block per model; markdown to stdout)
Per row: perplexity, change against that model's own all-exact dataflow R0 (rms-exact_swiglu-exact_attn-fp) and the paired standard error of the change
(per-window mean nll differences; the window is the sample), significant when |change| > 2 SE.
"""
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "models")); sys.path.insert(0, os.path.join(HERE, "..", "llama32_1b"))
import ablate_ppl as A  # noqa: E402
import fw_torch as T  # noqa: E402

LABEL = {("exact", "exact", "fp"): "R0 all exact (W8A8 dataflow, float attention)",
         ("hw", "exact", "fp"): "RMSNorm alone",
         ("exact", "hw", "fp"): "SwiGLU alone",
         ("exact", "exact", "hw"): "softmax attention alone",
         ("hw", "hw", "fp"): "RMSNorm + SwiGLU (float attention)",
         ("hw", "exact", "hw"): "RMSNorm + attention",
         ("exact", "hw", "hw"): "SwiGLU + attention",
         ("hw", "hw", "hw"): "whole path (frozen design)"}


def stat(x, ref):
    dm = x.mean() - ref.mean()
    dw = x.mean(1) - ref.mean(1)
    return 100 * (np.exp(dm) - 1), 100 * dw.std(ddof=1) / np.sqrt(len(dw))


def block(name, d, variants, title):
    r0 = np.load(os.path.join(d, f"nll_{T.Ops('exact', 'exact', 'fp').tag()}.npy"))
    out = [f"{name}: {r0.shape[0]} windows of {r0.shape[1] + 2} tokens, {r0.size} scored tokens, R0 perplexity {np.exp(r0.mean()):.3f}. {title}", "",
           "| Row | Perplexity | vs R0 (%) | +-SE (%) | Significant |", "|---|---|---|---|---|"]
    for ops, lab in variants:
        f = os.path.join(d, f"nll_{ops.tag()}.npy")
        if not os.path.exists(f):
            out.append(f"| {lab} | missing | | | |"); continue
        x = np.load(f); c, se = stat(x, r0)
        out.append(f"| {lab} | {np.exp(x.mean()):.3f} | {c:+.2f} | {se:.2f} | {'yes' if abs(c) > 2 * se else 'no'} |")
    return out + [""]


def main():
    """scale_report.py <name>=<dir300> ... ; with <name>@2048=<dir2048> the long-window block (R0, frozen design, tile skip off)"""
    for kv in sys.argv[1:]:
        name, d = kv.split("=", 1)
        if name.endswith("@2048"):
            long_ = [(T.Ops("exact", "exact", "fp"), "R0 all exact"), (T.Ops("hw", "hw", "hw"), "frozen design (tile skip on)"),
                     (T.Ops("hw", "hw", "hw", ko=(("sm_tile_skip", False),)), "tile skip off")]
            print("\n".join(block(name, d, long_, "Windows of 2048 tokens.")))
        else:
            print("\n".join(block(name, d, [(T.Ops(*k), lab) for k, lab in LABEL.items()], "Windows 0..299 of the WikiText-2 test split.")))


if __name__ == "__main__":
    main()
