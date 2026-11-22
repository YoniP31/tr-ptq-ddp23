#!/usr/bin/env python3
"""Capture REAL activations from the clean W8A8 backbone (exact RMSNorm / SiLU / attention) in one pass, for the
offline use (e.g. the firmware calibration of `calibrate_fw.py`).

Per prompt, per layer: x (ln1 input), x1 (ln2 input), gate, up (SwiGLU inputs, short prompts only) and the
post-RoPE q, k, v (attention inputs). Saved as float32 to tools/data/llama32_1b/cache/acts.pkl.
Usage: python3 tools/scripts/llama32_1b/gather_activations.py   (~10 min, dominated by the two long prompts)
"""
import os
import pickle
import sys
import time

import numpy as np
import torch
from safetensors import safe_open

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision")); sys.path.insert(0, HERE)
from models.llama32_1b import (load_tokenizer, tokenize, transformer_block_w8a8_hw, load_w8a8_layer_weights,  # noqa: E402
                                N_LAYERS, CKPT_W8A8)
from models.vpu_softmax_attn import attention_exact_fast  # noqa: E402
from prompts import E2E_PROMPTS, CAL_PROMPTS, LONG_PROMPTS  # noqa: E402

CACHE = os.path.join(ROOT, "tools", "data", "llama32_1b", "cache", "acts.pkl")


def main():
    tok = load_tokenizer()
    with safe_open(os.path.join(CKPT_W8A8, "model.safetensors"), framework="pt") as f:
        embed = f.get_tensor("model.embed_tokens.weight").to(torch.float32).numpy()
    w8 = [load_w8a8_layer_weights(L) for L in range(N_LAYERS)]
    prompts = list(dict.fromkeys(CAL_PROMPTS + E2E_PROMPTS)) + LONG_PROMPTS
    data = []
    for prompt in prompts:
        ids = tokenize(tok, prompt); x = embed[ids]; layers = []; t0 = time.time()
        long = len(ids) >= 20
        for L in range(N_LAYERS):
            cap, att = {}, {}

            def grab(q, k, v, _a=att):
                _a.update(q=q.astype(np.float32), k=k.astype(np.float32), v=v.astype(np.float32))
                return attention_exact_fast(q, k, v)
            x = transformer_block_w8a8_hw(x, ids, w8[L], exact_rmsnorm=True, exact_silu=True, attn_fn=grab, capture=cap)
            d = dict(x=cap["x"].astype(np.float32), x1=cap["x1"].astype(np.float32), **att)
            if not long:                                   # gate/up are 8192 wide; keep them for the short prompts only
                d.update(gate=cap["gate"].astype(np.float32), up=cap["up"].astype(np.float32))
            layers.append(d)
        data.append(dict(prompt=prompt, ids=ids, long=long, layers=layers))
        print(f"{len(ids):4d} tokens ({time.time()-t0:.0f}s): {prompt[:55]!r}", flush=True)
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    pickle.dump(data, open(CACHE, "wb"))
    print("wrote", CACHE)


if __name__ == "__main__":
    main()
