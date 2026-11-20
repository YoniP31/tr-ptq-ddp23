#!/usr/bin/env python3
"""Lookup tables of the shared VPU datapath for the PyTorch port (tools/models/fw_torch.py), built with the validated numpy models.

  sigma   int64 [256]     sigmoid table of the SwiGLU chain, indexed by gate code + 128 (vpu_ops._sigma_table)
  rsq_tab int64 [2, 2^t]  reciprocal-sqrt mantissa table of the 'rsq' RMSNorm unit (vpu_ops.rsq_table; zeros otherwise)
  rms_inv int64 [65536]   RMSNorm inverse-rms register indexed by the rounded, W_MAC-saturated mean square mk (the scalar part of
                          vpu_ops.rms_trace; everything before mk is a plain integer sum of squares)
  raw     int64 [256]     exp backbone product for every int8 difference d (index d + 128)
  ln16    int64 [65536]   softmax-tile ln table (slice16 -> ln, int8-saturated) of the configuration
  knobs   json            the Knobs record the tables were built for

Usage: python3 tools/scripts/llama32_1b/export_tables.py [recommended|fallback|hw] [rms_k | knob=value ...]
Output: tools/data/llama32_1b/golden/tables_<name>.npz (checked: rms_inv against rms_trace on random rows)
"""
import dataclasses
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import models.vpu_ops as O  # noqa: E402
import models.vpu_softmax_attn as VA  # noqa: E402
import tr_vpu_model as V  # noqa: E402


def rms_inv_lut(K):
    anch = O._ANCH8
    out = np.zeros(1 << K.rms_w_mac, dtype=np.int64)
    k, b = K.rms_k, K.rms_inv_bits
    for mk in range(len(out)):
        lsk = O.ln_unit(mk, O.FW + k, K)
        log_s = ((lsk + (1 << (k - 1))) >> k) if (k > 0 and K.rms_round) else (lsk >> k)
        half = -((log_s + 1) >> 1) if K.rms_round else -(log_s >> 1)
        ctrl = max(-(1 << (2 * O.FW - 1)), min((1 << (2 * O.FW - 1)) - 1, half))
        growth = ctrl > 0
        guarded = -ctrl if growth else ctrl
        ew = V.exp_eval_raw(guarded, O.FW, anch, 8, 3) >> (8 - b)
        if growth:
            inv = ((1 << (2 * O.FW + 2 * b)) + (ew >> 1)) // max(ew, 1)
            if K.rms_inv_cap:
                inv = min(inv, K.rms_inv_cap)
            if b == 0:
                inv = min(inv, (1 << (2 * O.FW - 1)) - 1)
        else:
            inv = ew
        out[mk] = inv
    return out


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "recommended"
    K = {"recommended": O.RECOMMENDED, "fallback": O.FALLBACK, "hw": O.HW}[name]
    for extra in sys.argv[2:]:
        if "=" in extra:                                    # knob override key=value (JSON value): tables_<name>_<key><value>.npz, e.g. ln_segments=1
            key, val = extra.split("=", 1)
            K = dataclasses.replace(K, **{key: json.loads(val)}); name += f"_{key}{val}"
        else:                                               # rms_k override: tables_<name>_k<k>.npz
            K = dataclasses.replace(K, rms_k=int(extra)); name += f"_k{extra}"
    lut = rms_inv_lut(K) if K.rms_unit == "ln" else np.zeros(1 << K.rms_w_mac, dtype=np.int64)
    rng = np.random.default_rng(1)
    n = 2048
    sh = O.FW + int(np.log2(n)) - K.rms_k
    bad = 0
    for t in range(300 if K.rms_unit == "ln" else 0):
        x = np.clip(np.round(rng.standard_normal(n) * rng.choice([2, 8, 30, 60])), -128, 127).astype(np.int64)
        S = int(np.sum(x * x))
        mk = min(((S + (1 << (sh - 1))) >> sh) & 0xFFFFFFFF, (1 << K.rms_w_mac) - 1)
        bad += int(lut[mk] != O.rms_trace(x, K)["inv"])
    assert bad == 0, f"rms_inv table disagrees with rms_trace on {bad} rows"
    sigma = O.sigma_for(K)
    rsq = O.rsq_table(K.rsq_t, K.rsq_w) if K.rms_unit == "rsq" else np.zeros((2, 1), dtype=np.int64)
    raw = np.array([V.exp_eval_raw(d, 4, VA._ANCH, 8, 3) for d in range(-128, 128)], dtype=np.int64)
    ln16 = O._ln16(O._ln_key(K))
    out = os.path.join(ROOT, "tools", "data", "llama32_1b", "golden", f"tables_{name}.npz")
    np.savez(out, sigma=sigma, rsq_tab=rsq, rms_inv=lut, raw=raw, ln16=ln16, knobs=json.dumps(dataclasses.asdict(K)))
    print(f"{out}: sigma {sigma.shape}, rms_inv {lut.shape}, raw {raw.shape}, ln16 {ln16.shape}")


if __name__ == "__main__":
    main()
