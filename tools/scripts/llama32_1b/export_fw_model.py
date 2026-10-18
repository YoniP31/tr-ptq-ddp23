#!/usr/bin/env python3
"""Pack Llama-3.2-1B (W8A8 checkpoint) into the DDR image the firmware streams (tr_llama_layer, docs/llama/ROADMAP.md M5).

Output (tools/data/llama32_1b/fw/, git-ignored):
  model.bin          the image; every array starts at a 16-byte aligned byte offset (a DDR burst), layers at 4 KiB multiples
  model_layout.json  all offsets
  model_layout.h     the same as #defines for the firmware (TRM_*)

Global section: embed (bf16 bits, uint16 [vocab][hidden]; the firmware widens a row to float32 by shifting left 16), final_norm (f32 [hidden]),
lm_w (int8 [vocab][hidden], the tied embedding quantized per row, symmetric), lm_s (f32 [vocab] row scales), cos and sin (f32 [maxpos][D]).
Layer section: ln1, ln2 (f32 [hidden]); wq, wk, wv, wo, wg, wu, wd (int8 [out][in]) each followed by its per-row scale vector sq ... sd (f32);
qscale (f32 [32]), kscale, vscale (f32 [8]), smult (int32 [32], round(q_scale*k_scale/sqrt(D)*16*2^20) per query head),
bos_k, bos_v (int8 [8][64], K/V of the BOS token at position 0). Static scales and BOS entries come from calibrate_fw.py.

Usage: python3 tools/scripts/llama32_1b/export_fw_model.py [maxpos]
"""
import json
import math
import os
import sys

import numpy as np
import torch
from safetensors import safe_open

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import models.llama32_1b as M  # noqa: E402

SCALES = os.path.join(ROOT, "tools", "data", "llama32_1b", "fw_scales.npz")
OUT_DIR = os.path.join(ROOT, "tools", "data", "llama32_1b", "fw")
f32 = np.float32


class Packer:
    def __init__(self, fh, base=0):
        self.fh, self.pos, self.base = fh, 0, base

    def align(self, n):
        while self.pos % n:
            self.fh.write(b"\0"); self.pos += 1

    def put(self, arr, align=16):
        self.align(align)
        off = self.pos
        b = np.ascontiguousarray(arr).tobytes()
        self.fh.write(b); self.pos += len(b)
        return off


def quant_rows(w: np.ndarray):
    s = np.abs(w).max(axis=1) / 127.0
    s = np.where(s == 0, 1.0, s).astype(f32)
    return np.clip(np.round(w / s[:, None]), -128, 127).astype(np.int8), s


def main():
    maxpos = int(sys.argv[1]) if len(sys.argv) > 1 else 2048
    os.makedirs(OUT_DIR, exist_ok=True)
    sc = np.load(SCALES)
    qs, ks, vs, bk, bv = sc["q_scale"], sc["k_scale"], sc["v_scale"], sc["bos_k"], sc["bos_v"]
    with safe_open(os.path.join(M.CKPT_W8A8, "model.safetensors"), framework="pt") as f:
        embed_bf16 = f.get_tensor("model.embed_tokens.weight")
        fnorm = f.get_tensor("model.norm.weight").to(torch.float32).numpy()
    embed_bits = embed_bf16.view(torch.int16).numpy().view(np.uint16)
    lm_w, lm_s = quant_rows(embed_bf16.to(torch.float32).numpy())
    inv = M.compute_llama3_inv_freq(); cos, sin = M.rope_cos_sin(np.arange(maxpos), inv)

    lay = {"vocab": int(embed_bits.shape[0]), "hidden": M.HIDDEN_SIZE, "ffn": M.INTERMEDIATE_SIZE, "layers": M.N_LAYERS, "heads": M.N_HEADS,
           "kv_heads": M.N_KV_HEADS, "head_dim": M.HEAD_DIM, "maxpos": maxpos, "global": {}, "layer_fields": {}}
    path = os.path.join(OUT_DIR, "model.bin")
    with open(path, "wb") as fh:
        p = Packer(fh)
        for name, arr in (("embed", embed_bits), ("final_norm", fnorm.astype(f32)), ("lm_w", lm_w), ("lm_s", lm_s),
                          ("cos", cos.astype(f32)), ("sin", sin.astype(f32))):
            lay["global"][name] = p.put(arr)
        p.align(4096)
        layer0 = p.pos
        for L in range(M.N_LAYERS):
            start = p.pos
            w = M.load_w8a8_layer_weights(L)
            smult = np.array([round(float(qs[L][h]) * float(ks[L][h // (M.N_HEADS // M.N_KV_HEADS)]) / math.sqrt(M.HEAD_DIM) * 16 * (1 << 20))
                              for h in range(M.N_HEADS)], dtype=np.int32)
            fields = {}
            for name, arr in (("ln1", w["ln1"].astype(f32)), ("ln2", w["ln2"].astype(f32)),
                              ("wq", w["Wq_i8"]), ("sq", w["Wq_scale"].astype(f32)), ("wk", w["Wk_i8"]), ("sk", w["Wk_scale"].astype(f32)),
                              ("wv", w["Wv_i8"]), ("sv", w["Wv_scale"].astype(f32)), ("wo", w["Wo_i8"]), ("so", w["Wo_scale"].astype(f32)),
                              ("wg", w["Wgate_i8"]), ("sg", w["Wgate_scale"].astype(f32)), ("wu", w["Wup_i8"]), ("su", w["Wup_scale"].astype(f32)),
                              ("wd", w["Wdown_i8"]), ("sd", w["Wdown_scale"].astype(f32)),
                              ("qscale", qs[L].astype(f32)), ("kscale", ks[L].astype(f32)), ("vscale", vs[L].astype(f32)), ("smult", smult),
                              ("bos_k", bk[L]), ("bos_v", bv[L])):
                fields[name] = p.put(arr) - start
            p.align(4096)                                           # pad the layer to a 4 KiB multiple
            lay["layer_fields"] = fields
            lay.setdefault("layer_offsets", []).append(start)
            print(f"layer {L:2d} at {start:>12d} ({(p.pos - start) / 1e6:.1f} MB)", flush=True)
        lay["layer0"] = layer0
        lay["total_bytes"] = p.pos
    json.dump(lay, open(os.path.join(OUT_DIR, "model_layout.json"), "w"), indent=1)
    with open(os.path.join(OUT_DIR, "model_layout.h"), "w") as h:
        h.write("// AUTO-GENERATED by tools/scripts/llama32_1b/export_fw_model.py\n#ifndef TRM_LAYOUT_H\n#define TRM_LAYOUT_H\n")
        for k in ("vocab", "hidden", "ffn", "layers", "heads", "kv_heads", "head_dim", "maxpos"):
            h.write(f"#define TRM_{k.upper():<10} {lay[k]}\n")
        for k, v in lay["global"].items():
            h.write(f"#define TRM_G_{k.upper():<10} {v}u\n")
        for k, v in lay["layer_fields"].items():
            h.write(f"#define TRM_F_{k.upper():<8} {v}u   /* offset inside a layer */\n")
        h.write("static const unsigned TRM_LAYER_OFFSET[%d] = {%s};\n" % (lay["layers"], ", ".join(f"{o}u" for o in lay["layer_offsets"])))
        h.write(f"#define TRM_TOTAL_BYTES {lay['total_bytes']}ull\n#endif\n")
    print(f"wrote {path} ({lay['total_bytes'] / 1e9:.2f} GB)")


if __name__ == "__main__":
    main()
