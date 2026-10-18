"""tools/models/fw_model.py -- the whole Llama-3.2-1B in the firmware's dataflow, reading the same DDR image the firmware streams
(tools/scripts/llama32_1b/export_fw_model.py). Python predictor of what the platform computes: layers via layer_fw.step, BOS K/V from the
image, final VPU RMSNorm, LM head as an int8 raw matmul with per-row scales (tied embedding quantized per row).
"""
import json
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import models.layer_fw as LF  # noqa: E402

FW_DIR = os.path.join(ROOT, "tools", "data", "llama32_1b", "fw")
f32 = np.float32


class Model:
    def __init__(self, fw_dir=FW_DIR):
        self.lay = json.load(open(os.path.join(fw_dir, "model_layout.json")))
        self.mm = np.memmap(os.path.join(fw_dir, "model.bin"), dtype=np.uint8, mode="r")
        l = self.lay
        self.cfg = LF.Cfg(l["hidden"], l["heads"], l["kv_heads"], l["head_dim"], l["ffn"])
        g = l["global"]
        self.embed_bits = self._arr(g["embed"], np.uint16, (l["vocab"], l["hidden"]))
        self.final_norm = self._arr(g["final_norm"], f32, (l["hidden"],))
        self.lm_w = self._arr(g["lm_w"], np.int8, (l["vocab"], l["hidden"]))
        self.lm_s = self._arr(g["lm_s"], f32, (l["vocab"],))
        self.cos = self._arr(g["cos"], f32, (l["maxpos"], l["head_dim"]))
        self.sin = self._arr(g["sin"], f32, (l["maxpos"], l["head_dim"]))
        self._lm64 = None

    def _arr(self, off, dt, shape):
        n = int(np.prod(shape)) * np.dtype(dt).itemsize
        return self.mm[off:off + n].view(dt).reshape(shape)

    def embed(self, tok: int) -> np.ndarray:
        return (self.embed_bits[tok].astype(np.uint32) << 16).view(f32)

    def layer(self, L: int):
        l, c = self.lay, self.cfg
        base = l["layer_offsets"][L]; F = l["layer_fields"]
        a = lambda name, dt, shape: self._arr(base + F[name], dt, shape)
        w = LF.Weights(
            a("ln1", f32, (c.hidden,)), a("ln2", f32, (c.hidden,)),
            a("wq", np.int8, (c.H * c.D, c.hidden)), a("wk", np.int8, (c.Hkv * c.D, c.hidden)), a("wv", np.int8, (c.Hkv * c.D, c.hidden)),
            a("wo", np.int8, (c.hidden, c.H * c.D)), a("wg", np.int8, (c.ffn, c.hidden)), a("wu", np.int8, (c.ffn, c.hidden)),
            a("wd", np.int8, (c.hidden, c.ffn)),
            a("sq", f32, (c.H * c.D,)), a("sk", f32, (c.Hkv * c.D,)), a("sv", f32, (c.Hkv * c.D,)), a("so", f32, (c.hidden,)),
            a("sg", f32, (c.ffn,)), a("su", f32, (c.ffn,)), a("sd", f32, (c.hidden,)),
            self.cos, self.sin, a("qscale", f32, (c.H,)), a("kscale", f32, (c.Hkv,)), a("vscale", f32, (c.Hkv,)))
        bos = (a("bos_k", np.int8, (c.Hkv, c.D)), a("bos_v", np.int8, (c.Hkv, c.D)))
        return w, bos

    def lm_head(self, xn: np.ndarray) -> np.ndarray:
        """Logits of one normalized hidden vector: dynamic int8 activation, exact int32 accumulators, per-row weight scales."""
        x8, xs = LF.quant_dyn(xn)
        if self._lm64 is None:
            self._lm64 = np.asarray(self.lm_w, dtype=np.float64)
        acc = (self._lm64 @ x8.astype(np.float64)).astype(np.int64).astype(np.int32)   # exact: |acc| < 2^53 in float64
        return (acc.astype(f32) * xs) * self.lm_s

    def forward_last(self, ids, tile, K=LF.O.RECOMMENDED):
        """Hidden state after the last layer for the last token, running all tokens through every layer. Returns (xn, per-layer outputs unused)."""
        c, n = self.cfg, len(ids)
        states = []
        ws = [self.layer(L) for L in range(self.lay["layers"])]
        x = np.stack([self.embed(t) for t in ids])
        for L, (w, bos) in enumerate(ws):
            st = LF.new_state(c, n)
            LF.load_bos(st, *bos)
            out = np.zeros_like(x)
            for p in range(1, n):
                out[p] = LF.step(c, w, x[p], p, st, tile, K)
            x = out
        return x[-1]

    def logits(self, ids, tile, K=LF.O.RECOMMENDED):
        x = self.forward_last(ids, tile, K)
        xn = LF.rms_hw(x, self.final_norm, K)
        return self.lm_head(xn)
