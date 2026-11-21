#!/usr/bin/env python3
"""Operator ablation of the perplexity on WikiText-2 windows: every combination of exact / hardware RMSNorm, SwiGLU and attention in the
firmware dataflow (tools/models/fw_torch.py). Resumable: finished variants are read back from <out>/nll_<tag>.npy.

Usage: python ablate_ppl.py --fw DIR --tables FILE --windows FILE --out DIR [--n 36] [--device cuda] [--batch 6]
                            [--variants core+ladder+decomp+sites+layers] [--alt name=ln16.npz ...] [--static name=e.npy ...]
  core    the 8 combinations of {exact, hw}^3 (attention exact = 'fp')
  ladder  attention exact -> q8 -> qc -> hw with RMSNorm and SwiGLU exact
  decomp  single-effect probes of every RMSNorm and SwiGLU stage, all else exact (fw_torch.Model.rms / .swiglu docstrings)
  sites   RMSNorm hw at ln1 only / ln2 only / the final norm only
  fixes   RMSNorm output range (hwdyn, hwf3, hwf2) and SwiGLU direct-int8 (hwdirect), alone and combined
  fold    gamma folded into the following weights (exactfold is the control: exact norm, folded weights)
  best    dedicated reciprocal-sqrt unit (rsq), Q5.3 output (f3), exact SwiGLU output scale (hwx), and their combinations
  wide    12- and 16-bit output codes (rsq<fo>b<bits>, hw<bits>)
  rmsonly RMSNorm hw / hwdyn / hwf3 alone
  ln2layers / ln1layers  hardware RMSNorm at one layer's ln2 (ln1) only, 32 layers
  layers  RMSNorm (ln1+ln2) or SwiGLU hardware in one layer at a time
  loo     leave-one-out of the parts of the frozen design (tables_hw.npz), whole path: one part removed per row, plus all removed together (needs --alt seg1=... --static med=...)
  loo_in  leave-one-in: all parts removed (R2) with one part restored per row
  skip2048 masked-tile skip on / off (frozen design, whole path)
  loo_app the per-site rounding rows and the 12-bit silu sufficiency row of the leave-one-out study
Groups combine with '+'.
Output: per-variant nll arrays (float64 [n, N-2]) and a table of perplexity and mean-nll change against the all-exact baseline.
"""
import argparse
import dataclasses
import itertools
import os
import sys
import time

import numpy as np
import torch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "models"))
import fw_torch as T  # noqa: E402


RMS_SUB = ("inq", "outq", "outclip", "outround", "inv", "hw")
SW_SUB = ("gclip", "ground", "gq", "gsig", "gsc", "uq", "oq", "hw")


def variants(spec):
    ex = lambda **kw: T.Ops(**{"rms": "exact", "swiglu": "exact", "attn": "fp", **kw})
    core = [T.Ops(r, s, a) for r, s, a in itertools.product(("exact", "hw"), ("exact", "hw"), ("fp", "hw"))]
    out = []
    for part in spec.split("+"):
        if part == "core":
            out += core
        elif part == "ladder":
            out += [T.Ops("exact", "exact", a) for a in ("q8", "qc", "hw")]
        elif part == "decomp":                       # single-effect probes of every stage of RMSNorm and SwiGLU
            out += [ex(rms=m) for m in RMS_SUB] + [ex(swiglu=m) for m in SW_SUB]
        elif part == "sites":                        # which RMSNorm site carries the cost
            out += [ex(rms="hw", rms_sites=s) for s in (("ln1",), ("ln2",), ("final",))]
        elif part == "fixes":                        # candidate dataflow / datapath fixes
            out += [ex(rms=m) for m in ("hwdyn", "hwf3", "hwf2")] + [ex(swiglu="hwdirect"), T.Ops("hw", "hwdirect", "hw"), T.Ops("hwdyn", "hwdirect", "hw"), T.Ops("hwdyn", "hw", "hw")]
        elif part == "fold":                         # gamma folded into the next weights: no dequantize / requantize of the norm output
            out += [ex(rms=m) for m in ("exactfold", "hwfold", "hwf3fold", "hwf2fold")] + [T.Ops("hwf3fold", "hwdirect", "hw"), T.Ops("hwf3", "hwdirect", "hw"), T.Ops("hwf3", "hw", "hw")]
        elif part == "ideal":                        # ceilings: perfect inverse-rms register; exact (non power-of-two) SwiGLU output scale
            out += [ex(rms=m) for m in ("hwx", "hwf3x")] + [ex(swiglu="oqx"), T.Ops("hwf3x", "hw", "hw"), T.Ops("hwf3x", "oqx", "hw")]
        elif part == "best":                         # practical versions of the fixes
            out += [ex(rms="hwrsq"), ex(rms="hwf3rsq"), ex(swiglu="hwx"), T.Ops("hwf3rsq", "hw", "hw"), T.Ops("hwf3", "hwx", "hw"), T.Ops("hwf3rsq", "hwx", "hw"), T.Ops("hwf3rsq", "hwx", "fp")]
        elif part == "wide":                         # wider output codes: 12 or 16 bits for RMSNorm (fractional bits chosen to span +-16) and SwiGLU
            out += [ex(rms=m) for m in ("rsq3b8", "rsq6b11", "rsq7b12", "rsq8b13", "rsq10b16")] + [ex(swiglu=m) for m in ("hw10", "hw12", "hw16")] \
                + [T.Ops("rsq7b12", "hw12", "hw"), T.Ops("rsq7b12", "hw", "hw"), T.Ops("rsq3b8", "hw12", "hw"), T.Ops("rsq10b16", "hw16", "hw")]
        elif part == "sigma":                        # sigmoid table of the SwiGLU chain: contents, symmetry, size, and the shared exp + reciprocal route
            out += [ex(swiglu=f"hw@{v}") for v in ("id6", "sym6", "id7", "id8", "d1", "d2", "d3", "rcp8_6", "rcp8_5", "rcp8_4", "rcp10_6", "rcp10_5", "rcp12_6")]
        elif part == "rsqtab":                       # reciprocal-sqrt mantissa table: index bits and entry bits (Q5.3 output code)
            out += [ex(rms=f"rsq3b8t{t}w{w}") for t, w in ((8, 16), (7, 16), (6, 16), (5, 16), (4, 16), (6, 12), (6, 10), (5, 10), (4, 8), (3, 8))]
        elif part == "sigma2":                       # symmetric + bucketed tables, with the exp + reciprocal route at 12-bit scratch precision
            out += [ex(swiglu=f"hw@{v}") for v in ("sd1", "sd2", "sd3", "rcp8_7", "rcp8_8")] + [T.Ops("exact", f"hw12@{v}", "fp") for v in ("id6", "sd1", "rcp8_6")]
        elif part == "rsqtab12":                     # the same table sweep at the 12-bit output code (rsq7b12)
            out += [ex(rms=f"rsq7b12t{t}w{w}") for t, w in ((8, 16), (6, 16), (5, 16), (4, 16), (3, 16), (2, 16), (4, 12), (3, 12), (3, 10), (2, 10))]
        elif part == "combined":                     # small tables (symmetric 64-entry sigma, 16/32-entry rsq) with the 12-bit output codes, whole firmware path
            out += [T.Ops("rsq7b12", "hw12", "hw"), T.Ops("rsq7b12t5w12", "hw12@sd1", "hw"), T.Ops("rsq7b12t4w12", "hw12@sd1", "hw"), T.Ops("rsq7b12t5w16", "hw12@sd1", "hw"),
                    T.Ops("rsq7b12t5w12", "hw12", "hw"), T.Ops("rsq7b12", "hw12@sd1", "hw"), T.Ops("rsq7b12t5w12", "hw12@sd1", "fp"), T.Ops("rsq7b12t5w12", "hw12@sd1c", "hw"), T.Ops("rsq7b12t5w12", "hw12@sd2c", "hw"), ex(rms="rsq7b12t5w12"), ex(swiglu="hw12@sd1")]
        elif part == "rsqpar":                       # parity folded into the reciprocal-sqrt table (2 x 2^t entries, no separate sqrt(2) factor), 12-bit output
            tw = ((5, 12), (5, 14), (5, 16), (4, 12), (4, 14), (4, 16), (3, 12), (6, 12))
            out += [ex(rms=f"rsq7b12pt{t}w{w}") for t, w in tw] + [T.Ops(f"rsq7b12pt{t}w{w}", "hw12@sd1", "hw") for t, w in ((5, 12), (4, 12), (5, 16), (3, 12), (3, 10), (3, 14), (2, 12))] + [ex(rms=f"rsq7b12pt{t}w{w}") for t, w in ((3, 10), (3, 14), (2, 12))]
        elif part == "hw":                           # with tables_hw.npz: the knob-driven integer hardware model (vpu_ops.HW), each operator alone and all
            out += [ex(rms="hw"), ex(swiglu="hw"), T.Ops("hw", "hw", "fp"), T.Ops("hw", "hw", "hw")]
        elif part == "lnexp":                        # ideal ln/exp route, log-domain value at f fractional bits (12-bit output): the best the shared ln / exp could do
            out += [ex(rms=f"rlnf{f}") for f in (3, 4, 5, 6, 7, 8, 10)]
        elif part == "rsqmk":                        # reciprocal-sqrt unit fed by the rounded mean mk (shares the ln lane's leading-one detector and normalizer), 12-bit output
            out += [ex(rms=f"rsqm{t}w{w}") for t, w in ((3, 12), (4, 12), (5, 12), (4, 14), (4, 16), (6, 12))] + [ex(rms="rsq7b12pt4w12"), ex(rms="rsq7b12pt5w12")]
        elif part == "big":                          # candidate-hardware configurations on a large window set (run with tables_hw.npz)
            out += [ex(rms="hw"), ex(swiglu="hw"), T.Ops("hw", "hw", "fp"), T.Ops("hw", "hw", "hw"), ex(rms="rsq7b12pt4w12"), ex(rms="rsq7b12pt5w12"), ex(rms="rsqm4w12"), ex(rms="rlnf4"), ex(rms="rlnf6"),
                    T.Ops("rsq7b12pt4w12", "hw", "hw"), T.Ops("rsq7b12pt5w12", "hw", "hw")]
        elif part in ("loo", "loo_app"):
            fz = T.Ops("hw", "hw", "hw")
            ko = lambda **kw: tuple(sorted(kw.items()))
            rows = [("rms_round", False), ("rms_apply_round", False), ("sw_silu_round", False), ("sw_apply_round", False)]
            if part == "loo":
                everything = ko(**dict(rows), rms_out_frac=4, rms_out_bits=8, sw_out_bits=8, sw_scratch_bits=8, sm_tile_skip=False)
                out += [fz,
                        dataclasses.replace(fz, tbl="seg1"),                                              # 1a: one linear segment instead of two in the ln unit's mantissa fit (softmax)
                        dataclasses.replace(fz, ko=ko(**dict(rows))),                                     # 2a: floor at every rounding shift
                        dataclasses.replace(fz, se="med"),                                                # 3b: static per-layer SwiGLU gain
                        dataclasses.replace(fz, ko=ko(rms_out_frac=4, rms_out_bits=8)),                   # 4a: 8-bit RMSNorm code
                        dataclasses.replace(fz, ko=ko(sw_out_bits=8)),                                    # 4b: 8-bit SwiGLU code
                        dataclasses.replace(fz, ko=ko(rms_out_frac=4, rms_out_bits=8, sw_out_bits=8)),    # 4c: both
                        dataclasses.replace(fz, ko=ko(sw_scratch_bits=8)),                                # 5b: 8-bit silu
                        dataclasses.replace(fz, rms="rlnf4"),                                             # reciprocal-sqrt unit -> ideal ln/exp route at 4 fractional bits
                        dataclasses.replace(fz, ko=ko(sm_tile_skip=False)),                               # masked-tile skip off
                        dataclasses.replace(fz, rms="rlnf4", ko=everything, tbl="seg1", se="med_r2")]     # R2: everything removed (static gain calibrated under R2's own knobs)
            else:
                out += [dataclasses.replace(fz, ko=ko(**{k: v})) for k, v in rows] + [dataclasses.replace(fz, ko=ko(sw_scratch_bits=None))]      # 2b-2e, 5a
        elif part == "loo_gain":                     # robustness of row 3b to the calibration percentile (needs --static med=... p5=... min=...)
            fz = T.Ops("hw", "hw", "hw")
            out += [fz] + [dataclasses.replace(fz, se=n) for n in ("med", "p5", "min")]
        elif part == "loo_in":                       # leave-one-in: R2 (all parts removed) with one part restored at a time (needs --static med=... med_r2=...)
            fz = T.Ops("hw", "hw", "hw")
            floors = dict(rms_round=False, rms_apply_round=False, sw_silu_round=False, sw_apply_round=False)
            r2 = dict(floors, rms_out_frac=4, rms_out_bits=8, sw_out_bits=8, sw_scratch_bits=8, sm_tile_skip=False)
            ko = lambda d: tuple(sorted(d.items()))
            R2 = dict(rms="rlnf4", ko=ko(r2), tbl="seg1", se="med_r2")
            def back(**ch):
                d = {**R2, **ch}
                return dataclasses.replace(fz, **d)
            drop = lambda *ks: ko({k: v for k, v in r2.items() if k not in ks})
            out += [back(),                                                                       # R2
                    back(tbl=""),                                                                 # + 1a mantissa fit
                    back(ko=drop(*floors)),                                                       # + 2a rounded shifts
                    back(se=""),                                                                  # + 3b row gain
                    back(ko=drop("rms_out_frac", "rms_out_bits", "sw_out_bits"), se="med"),       # + 4 12-bit codes (static gain calibrated for 12-bit codes)
                    back(ko=drop("sw_scratch_bits")),                                             # + 5b 12-bit silu
                    back(rms="hw"),                                                               # + 6 reciprocal-sqrt unit
                    back(ko=drop("sm_tile_skip"))]                                                # + 7 tile skip
        elif part == "skip2048":                     # masked-tile skip on and off, whole path (run on the 2048-token windows)
            fz = T.Ops("hw", "hw", "hw")
            out += [fz, dataclasses.replace(fz, ko=(("sm_tile_skip", False),))]
        elif part == "smq":                          # ln-to-exp interface study (run once with tables_hw.npz and once with tables_hw_sm_q46.npz): R0, attention alone, whole path
            out += [T.Ops("exact", "exact", "fp"), T.Ops("exact", "exact", "hw"), T.Ops("hw", "hw", "hw")]
        elif part == "rmsonly":                      # RMSNorm hardware alone (used when sweeping the table configuration)
            out += [ex(rms=m) for m in ("hw", "hwdyn", "hwf3")]
        elif part == "rmsrange":                     # RMSNorm output code range: Q5.7 (frozen, +-16) against Q6.6 (+-32) and Q7.5 (+-64 = sqrt(4096), never clips), 12-bit code
            ko_ = lambda f: (("rms_out_frac", f),)
            out += [T.Ops("hw", "exact", "fp", ko=ko_(f)) for f in (6, 5)] + [T.Ops("hw", "hw", "hw", ko=ko_(f)) for f in (6, 5)]
        elif part == "ln2layers":                    # hardware RMSNorm at ln2 of one layer only (32 layers: Llama-3.1-8B), everything else exact
            out += [ex(rms="hw", rms_sites=("ln2",), rms_layers=(L,)) for L in range(32)]
        elif part == "ln1layers":                    # the same at ln1
            out += [ex(rms="hw", rms_sites=("ln1",), rms_layers=(L,)) for L in range(32)]
        elif part == "layers":                       # each layer alone
            out += [ex(rms="hw", rms_sites=("ln1", "ln2"), rms_layers=(L,)) for L in range(16)] + [ex(swiglu="hw", sw_layers=(L,)) for L in range(16)]
        else:
            raise SystemExit(f"unknown variant group {part!r}")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fw", required=True); ap.add_argument("--tables", required=True); ap.add_argument("--windows", required=True)
    ap.add_argument("--out", required=True); ap.add_argument("--n", type=int, default=0); ap.add_argument("--device", default="cuda")
    ap.add_argument("--batch", type=int, default=6); ap.add_argument("--variants", default="core")
    ap.add_argument("--stream", action="store_true", help="layer-major evaluation with the weights streamed to the device (models that do not fit the card)")
    ap.add_argument("--alt", action="append", default=[], help="name=path.npz: alternative softmax ln16 table (Ops.tbl)")
    ap.add_argument("--static", action="append", default=[], help="name=path.npy: static SwiGLU gain exponent per layer (Ops.se)")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    win = np.load(a.windows).astype(np.int64)
    if a.n:
        win = win[:a.n]
    m = T.Model(a.fw, a.tables, a.device, stream=a.stream)
    for kv in a.alt:
        k, v = kv.split("=", 1)
        m.alt_ln16[k] = torch.from_numpy(np.ascontiguousarray(np.load(v, allow_pickle=True)["ln16"])).to(a.device)
    for kv in a.static:
        k, v = kv.split("=", 1)
        m.static_e[k] = np.load(v).astype(np.int64)
    base = T.Ops("exact", "exact", "fp")
    res = {}
    for ops in [base] + [o for o in variants(a.variants) if o != base]:
        f = os.path.join(a.out, f"nll_{ops.tag()}.npy")
        if os.path.exists(f):
            res[ops] = np.load(f); print(f"{ops.tag()}: cached", flush=True); continue
        t0 = time.time()
        res[ops] = m.nll_all(torch.from_numpy(win), ops, a.batch, log=lambda L: print(f"  {ops.tag()} layer {L} ({time.time() - t0:.0f} s)", flush=True) if m.stream else None)
        np.save(f, res[ops]); print(f"  {ops.tag()} done in {time.time() - t0:.0f} s", flush=True)
    b = res[base].mean()
    print(f"\n{'variant':72} {'ppl':>8} {'nll':>8} {'d nll':>8} {'d ppl %':>8}   ({len(win)} windows, {res[base].size} tokens)")
    for ops, nll in res.items():
        print(f"{ops.tag():72} {np.exp(nll.mean()):8.3f} {nll.mean():8.4f} {nll.mean() - b:+8.4f} {100 * (np.exp(nll.mean() - b) - 1):+8.2f}")


if __name__ == "__main__":
    main()
