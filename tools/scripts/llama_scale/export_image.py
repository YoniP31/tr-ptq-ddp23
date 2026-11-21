#!/usr/bin/env python3
"""DDR image of the firmware flow for any Llama-3 W8A8 (compressed-tensors) checkpoint: the generic form of scripts/llama32_1b/export_fw_model.py.
All dimensions come from the checkpoint's config.json (hidden, ffn, layers, heads, kv heads, head_dim, RoPE llama3 parameters, tied or untied head).
Same layout as the 1B image (model.bin, model_layout.json, model_layout.h): fw_torch.Model and the firmware read it unchanged.

  export_image.py export --ckpt DIR --out DIR [--maxpos 2048]     image with placeholder static scales (q/k/v scale 1, BOS K/V 0)
  export_image.py patch  --out DIR --scales scales.npz             write q_scale, k_scale, v_scale, bos_k, bos_v (and smult) into an existing image in place
  export_image.py hash   --out DIR                                 SHA-256 of model.bin (to compare images exported on different machines)

The head: tied checkpoints quantize the embedding per row (symmetric int8); untied ones quantize lm_head.weight the same way (it is bf16 in the checkpoint,
`ignore: [lm_head]`). The embedding stays bf16 bits.
"""
import argparse
import hashlib
import json
import math
import os

import numpy as np
import torch
from safetensors import safe_open

f32 = np.float32


class Packer:
    def __init__(self, fh):
        self.fh, self.pos = fh, 0

    def align(self, n):
        pad = (-self.pos) % n
        if pad:
            self.fh.write(b"\0" * pad); self.pos += pad

    def put(self, arr, align=16):
        self.align(align)
        off = self.pos
        b = np.ascontiguousarray(arr).tobytes()
        self.fh.write(b); self.pos += len(b)
        return off


class Ckpt:
    """Tensors of a (possibly sharded) safetensors checkpoint by name."""

    def __init__(self, d):
        self.d = d
        idx = os.path.join(d, "model.safetensors.index.json")
        self.map = json.load(open(idx))["weight_map"] if os.path.exists(idx) else None
        self.files = {}

    def get(self, name):
        fn = self.map[name] if self.map else "model.safetensors"
        if fn not in self.files:
            self.files[fn] = safe_open(os.path.join(self.d, fn), framework="pt")
        return self.files[fn].get_tensor(name)

    def has(self, name):
        return (name in self.map) if self.map else name in self.get_keys()

    def get_keys(self):
        return list(safe_open(os.path.join(self.d, "model.safetensors"), framework="pt").keys())


def llama3_inv_freq(D, theta, factor, low, high, orig):
    inv = 1.0 / (theta ** (np.arange(0, D, 2, dtype=np.float64) / D))
    lw, hw = orig / low, orig / high
    wl = 2 * np.pi / inv
    il = np.where(wl > lw, inv / factor, inv)
    sm = (orig / wl - low) / (high - low)
    sinv = (1 - sm) * il / factor + sm * il
    return np.where(~(wl < hw) & ~(wl > lw), sinv, il)


def quant_rows(w):
    s = np.abs(w).max(axis=1) / 127.0
    s = np.where(s == 0, 1.0, s).astype(f32)
    return np.clip(np.round(w / s[:, None]), -128, 127).astype(np.int8), s


def export(a):
    cfg = json.load(open(os.path.join(a.ckpt, "config.json")))
    hid, ffn, nl, H, Hkv = cfg["hidden_size"], cfg["intermediate_size"], cfg["num_hidden_layers"], cfg["num_attention_heads"], cfg["num_key_value_heads"]
    D = cfg.get("head_dim") or hid // H
    rs = cfg["rope_scaling"]
    assert rs["rope_type"] == "llama3", rs
    tied = cfg.get("tie_word_embeddings", False)
    ck = Ckpt(a.ckpt)
    os.makedirs(a.out, exist_ok=True)
    inv = llama3_inv_freq(D, cfg["rope_theta"], rs["factor"], rs["low_freq_factor"], rs["high_freq_factor"], rs["original_max_position_embeddings"])
    fr = np.outer(np.arange(a.maxpos, dtype=np.float64), inv); emb = np.concatenate([fr, fr], -1)
    cos, sin = np.cos(emb).astype(f32), np.sin(emb).astype(f32)
    embed_bf16 = ck.get("model.embed_tokens.weight")
    embed_bits = embed_bf16.view(torch.int16).numpy().view(np.uint16)
    head = embed_bf16 if tied else ck.get("lm_head.weight")
    lm_w, lm_s = [], []
    for r0 in range(0, head.shape[0], 16384):                          # in blocks, the float copy of an 8B head is 2 GB
        q, s = quant_rows(head[r0:r0 + 16384].to(torch.float32).numpy()); lm_w.append(q); lm_s.append(s)
    lm_w, lm_s = np.concatenate(lm_w), np.concatenate(lm_s)
    fnorm = ck.get("model.norm.weight").to(torch.float32).numpy()
    lay = {"vocab": int(embed_bits.shape[0]), "hidden": hid, "ffn": ffn, "layers": nl, "heads": H, "kv_heads": Hkv, "head_dim": D, "maxpos": a.maxpos,
           "global": {}, "layer_fields": {}, "source": cfg.get("_name_or_path", ""), "tied": bool(tied), "rms_eps": cfg.get("rms_norm_eps", 1e-5)}
    path = os.path.join(a.out, "model.bin")
    with open(path, "wb") as fh:
        p = Packer(fh)
        for name, arr in (("embed", embed_bits), ("final_norm", fnorm.astype(f32)), ("lm_w", lm_w), ("lm_s", lm_s), ("cos", cos), ("sin", sin)):
            lay["global"][name] = p.put(arr)
        p.align(4096)
        lay["layer0"] = p.pos
        for L in range(nl):
            start = p.pos
            pre = f"model.layers.{L}."
            g32 = lambda n: ck.get(pre + n).to(torch.float32).numpy()
            gi8 = lambda n: ck.get(pre + n).numpy()
            gsc = lambda n: ck.get(pre + n).to(torch.float32).numpy().reshape(-1)
            fields = {}
            for name, arr in (("ln1", g32("input_layernorm.weight")), ("ln2", g32("post_attention_layernorm.weight")),
                              ("wq", gi8("self_attn.q_proj.weight")), ("sq", gsc("self_attn.q_proj.weight_scale")),
                              ("wk", gi8("self_attn.k_proj.weight")), ("sk", gsc("self_attn.k_proj.weight_scale")),
                              ("wv", gi8("self_attn.v_proj.weight")), ("sv", gsc("self_attn.v_proj.weight_scale")),
                              ("wo", gi8("self_attn.o_proj.weight")), ("so", gsc("self_attn.o_proj.weight_scale")),
                              ("wg", gi8("mlp.gate_proj.weight")), ("sg", gsc("mlp.gate_proj.weight_scale")),
                              ("wu", gi8("mlp.up_proj.weight")), ("su", gsc("mlp.up_proj.weight_scale")),
                              ("wd", gi8("mlp.down_proj.weight")), ("sd", gsc("mlp.down_proj.weight_scale")),
                              ("qscale", np.ones(H, f32)), ("kscale", np.ones(Hkv, f32)), ("vscale", np.ones(Hkv, f32)),
                              ("smult", np.zeros(H, np.int32)), ("bos_k", np.zeros((Hkv, D), np.int8)), ("bos_v", np.zeros((Hkv, D), np.int8))):
                fields[name] = p.put(arr.astype(f32) if arr.dtype in (np.float64,) else arr) - start
            p.align(4096)
            lay["layer_fields"] = fields
            lay.setdefault("layer_offsets", []).append(start)
            print(f"layer {L:2d} at {start:>12d} ({(p.pos - start) / 1e6:.1f} MB)", flush=True)
        lay["total_bytes"] = p.pos
    json.dump(lay, open(os.path.join(a.out, "model_layout.json"), "w"), indent=1)
    with open(os.path.join(a.out, "model_layout.h"), "w") as h:
        h.write("// AUTO-GENERATED by tools/scripts/llama_scale/export_image.py\n#ifndef TRM_LAYOUT_H\n#define TRM_LAYOUT_H\n")
        for k in ("vocab", "hidden", "ffn", "layers", "heads", "kv_heads", "head_dim", "maxpos"):
            h.write(f"#define TRM_{k.upper():<10} {lay[k]}\n")
        for k, v in lay["global"].items():
            h.write(f"#define TRM_G_{k.upper():<10} {v}u\n")
        for k, v in lay["layer_fields"].items():
            h.write(f"#define TRM_F_{k.upper():<8} {v}u   /* offset inside a layer */\n")
        h.write("static const unsigned TRM_LAYER_OFFSET[%d] = {%s};\n" % (lay["layers"], ", ".join(f"{o}u" for o in lay["layer_offsets"])))
        h.write(f"#define TRM_TOTAL_BYTES {lay['total_bytes']}ull\n#endif\n")
    print(f"wrote {path} ({lay['total_bytes'] / 1e9:.2f} GB)")


def patch(a):
    lay = json.load(open(os.path.join(a.out, "model_layout.json")))
    sc = np.load(a.scales)
    qs, ks, vs, bk, bv = sc["q_scale"], sc["k_scale"], sc["v_scale"], sc["bos_k"], sc["bos_v"]
    H, Hkv, D = lay["heads"], lay["kv_heads"], lay["head_dim"]
    mm = np.memmap(os.path.join(a.out, "model.bin"), dtype=np.uint8, mode="r+")
    F = lay["layer_fields"]

    def put(off, arr):
        b = np.ascontiguousarray(arr).view(np.uint8).reshape(-1)
        mm[off:off + b.size] = b
    for L in range(lay["layers"]):
        base = lay["layer_offsets"][L]
        smult = np.array([round(float(qs[L][h]) * float(ks[L][h // (H // Hkv)]) / math.sqrt(D) * 16 * (1 << 20)) for h in range(H)], dtype=np.int32)
        for name, arr in (("qscale", qs[L].astype(f32)), ("kscale", ks[L].astype(f32)), ("vscale", vs[L].astype(f32)), ("smult", smult),
                          ("bos_k", bk[L].astype(np.int8)), ("bos_v", bv[L].astype(np.int8))):
            put(base + F[name], arr)
    mm.flush()
    print("patched", a.out)


def sha(a):
    h = hashlib.sha256()
    with open(os.path.join(a.out, "model.bin"), "rb") as f:
        for blk in iter(lambda: f.read(1 << 24), b""):
            h.update(blk)
    print(h.hexdigest())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["export", "patch", "hash"]); ap.add_argument("--ckpt"); ap.add_argument("--out", required=True)
    ap.add_argument("--maxpos", type=int, default=2048); ap.add_argument("--scales")
    a = ap.parse_args()
    {"export": export, "patch": patch, "hash": sha}[a.cmd](a)


if __name__ == "__main__":
    main()
