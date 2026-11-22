#!/usr/bin/env python3
"""Generate test data for apps/llama_layer_test: one decoder layer of a small Llama-shaped model (hidden 32, 2 query heads, 1 kv head,
D = 16, ffn 64) run token by token over a 20-token sequence, expected outputs from tools/models/layer_fw.py (the bit-exact model of
the firmware's float32 + VPU + MAC dataflow with the vpu_ops.HW knobs: reciprocal-sqrt RMSNorm, symmetric sigma, 12-bit codes, tile results from the bit-exact softmax model with the shipped ln table).

Usage: python3 tools/scripts/testgen/gen_llama_layer.py
Output: src/ips/pulpenix_sw/apps/llama_layer_test/weights.h (everything embedded in the image), and for apps/llama_layer_ddr_test the
same layer with weights, scales, gammas and RoPE tables in a pseudo-DDR image (ddr_sim_mem.hex, 128-bit lines, MSB first; build the
simulation with XRUN_FLAGS="+define+DDR_INTRFC+PSD_DDR+SIM_PRELOAD_DDR") plus a small weights.h with their byte offsets.
"""
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
from infra.emit import c_array, write_header  # noqa: E402
import models.layer_fw as LF  # noqa: E402
import models.vpu_ops as O  # noqa: E402
import models.llama32_1b as M  # noqa: E402
from models import vpu_softmax_attn as VA  # noqa: E402

GOLDEN = os.path.join(ROOT, "tools", "data", "llama32_1b", "golden", "golden_vectors.npz")
OUT = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "llama_layer_test", "weights.h")
DDR_APP = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "llama_layer_ddr_test")
CFG = LF.Cfg(hidden=32, H=2, Hkv=1, D=16, ffn=64)
T = 20
f32 = np.float32


def carray_f(name, arr):
    a = np.asarray(arr, dtype=f32).reshape(-1)
    shape = "".join(f"[{s}]" for s in np.asarray(arr).shape)
    body = ", ".join(f"{float(v):.9e}f" if np.isfinite(v) else "0.0f" for v in a)
    return f"static const float {name}{shape} = {{{body}}};"


def ddr_image(w):
    """Concatenate the layer's big arrays, each at a 16-byte aligned offset. Returns (bytes, {name: offset})."""
    items = [("ln1", w.ln1), ("ln2", w.ln2), ("wq", w.Wq), ("sq", w.sq_), ("wk", w.Wk), ("sk", w.sk_), ("wv", w.Wv), ("sv", w.sv_),
             ("wo", w.Wo), ("so", w.so_), ("wg", w.Wg), ("sg", w.sg_), ("wu", w.Wu), ("su", w.su_), ("wd", w.Wd), ("sd", w.sd_),
             ("cos", w.cos), ("sin", w.sin)]
    blob, off = bytearray(), {}
    for name, a in items:
        while len(blob) % 16:
            blob.append(0)
        off[name] = len(blob)
        blob += np.ascontiguousarray(a).tobytes()
    while len(blob) % 16:
        blob.append(0)
    blob += bytes(32)                                   # headroom: the DDR read burst can run one line past a tensor
    return bytes(blob), off


def write_ddr_hex(path, blob):
    """$readmemh image. ddr_lib's load/store issue their command at address + 16 (pre-increment), so the logical byte address A reads
    image line A/16 + 1: one leading zero line makes logical address 0 the first byte of the blob."""
    with open(path, "w") as f:
        f.write("0" * 32 + "\n")
        for i in range(0, len(blob), 16):
            f.write("".join(f"{b:02x}" for b in reversed(blob[i:i + 16])) + "\n")


def make_weights(rng):
    c = CFG
    i8 = lambda r, k: rng.integers(-60, 61, size=(r, k)).astype(np.int8)
    sc = lambda r: (rng.uniform(0.5, 1.5, size=r) * 0.004).astype(f32)
    inv = M.compute_llama3_inv_freq(head_dim=c.D)
    cos, sin = M.rope_cos_sin(np.arange(T), inv)
    return LF.Weights(
        (1 + 0.2 * rng.normal(size=c.hidden)).astype(f32), (1 + 0.2 * rng.normal(size=c.hidden)).astype(f32),
        i8(c.H * c.D, c.hidden), i8(c.Hkv * c.D, c.hidden), i8(c.Hkv * c.D, c.hidden), i8(c.hidden, c.H * c.D),
        i8(c.ffn, c.hidden), i8(c.ffn, c.hidden), i8(c.hidden, c.ffn),
        sc(c.H * c.D), sc(c.Hkv * c.D), sc(c.Hkv * c.D), sc(c.hidden), sc(c.ffn), sc(c.ffn), sc(c.hidden),
        cos.astype(f32), sin.astype(f32), np.ones(c.H, f32), np.ones(c.Hkv, f32), np.ones(c.Hkv, f32))


def main():
    rng = np.random.default_rng(5)
    w = make_weights(rng)
    ln16 = np.load(GOLDEN, allow_pickle=True)["ln16"]

    def tile(x8):
        p, z = VA.softmax_hw_ex_vec(x8[None], ln16)
        return p[0], int(z[0])

    x = rng.normal(size=(T, CFG.hidden)).astype(f32)
    # static per-head scales from a calibration pass (the same recipe the firmware flow assumes)
    st = LF.new_state(CFG, T)
    dbg = []
    for p in range(T):
        d = {}
        LF.step(CFG, w, x[p], p, st, tile, O.HW, dbg=d)       # scales are still 1.0 here: only the float q/k/v are used
        dbg.append(d)
    qs = np.max([np.abs(d["q"]).max(axis=1) for d in dbg], axis=0) / f32(127)
    ks = np.max([np.abs(d["k"]).max(axis=1) for d in dbg], axis=0) / f32(127)
    vs = np.max([np.abs(d["v"]).max(axis=1) for d in dbg], axis=0) / f32(127)
    # the float q/k/v do not depend on the scales except through the residual path, which only the attention reads: recompute
    w.q_scale, w.k_scale, w.v_scale = qs.astype(f32), ks.astype(f32), vs.astype(f32)
    st = LF.new_state(CFG, T)
    out = np.stack([LF.step(CFG, w, x[p], p, st, tile, O.HW) for p in range(T)])
    smult = LF.score_mults(CFG, w).astype(np.int32)
    dims = "\n".join(f"#define LL_{k.upper():<8} {v}" for k, v in dict(hidden=CFG.hidden, h=CFG.H, hkv=CFG.Hkv, d=CFG.D, ffn=CFG.ffn, t=T).items())
    arrays = "\n".join([
        carray_f("ll_ln1", w.ln1), carray_f("ll_ln2", w.ln2),
        c_array("ll_wq", w.Wq), c_array("ll_wk", w.Wk), c_array("ll_wv", w.Wv), c_array("ll_wo", w.Wo),
        c_array("ll_wg", w.Wg), c_array("ll_wu", w.Wu), c_array("ll_wd", w.Wd),
        carray_f("ll_sq", w.sq_), carray_f("ll_sk", w.sk_), carray_f("ll_sv", w.sv_), carray_f("ll_so", w.so_),
        carray_f("ll_sg", w.sg_), carray_f("ll_su", w.su_), carray_f("ll_sd", w.sd_),
        carray_f("ll_cos", w.cos), carray_f("ll_sin", w.sin),
        carray_f("ll_qscale", w.q_scale), carray_f("ll_kscale", w.k_scale), carray_f("ll_vscale", w.v_scale),
        c_array("ll_smult", smult, "int32_t"),
        carray_f("ll_x", x), carray_f("ll_out_exp", out)])
    write_header(OUT, sections=["// -- Dimensions", dims, "// -- Weights, scales, tables, inputs and expected outputs", arrays], guard="LLAMA_LAYER_WEIGHTS_H")
    blob, off = ddr_image(w)
    write_ddr_hex(os.path.join(DDR_APP, "ddr_sim_mem.hex"), blob)
    ddr_dims = dims + "\n" + "\n".join(f"#define LL_DDR_{k.upper():<6} {v}u" for k, v in off.items())
    ddr_arrays = "\n".join([carray_f("ll_qscale", w.q_scale), carray_f("ll_kscale", w.k_scale), carray_f("ll_vscale", w.v_scale),
                             c_array("ll_smult", smult, "int32_t"), carray_f("ll_x", x), carray_f("ll_out_exp", out)])
    write_header(os.path.join(DDR_APP, "weights.h"), sections=["// -- Dimensions and DDR byte offsets", ddr_dims, "// -- Small tables, inputs, expected outputs", ddr_arrays],
                 guard="LLAMA_LAYER_DDR_WEIGHTS_H")
    print(f"{T} tokens -> {OUT} and {DDR_APP} ({len(blob)} DDR bytes); max |out - x| = {np.abs(out - x).max():.3f}")


if __name__ == "__main__":
    main()
