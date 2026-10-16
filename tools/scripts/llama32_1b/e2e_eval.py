#!/usr/bin/env python3
"""End-to-end 16-layer check on the clean W8A8 backbone: logit correlation / error / top-5 / next token vs the fp16
model, for the exact operators and for the shared-datapath configs in models/vpu_ops.py.
Usage: python3 e2e_eval.py [exact recommended fallback ...] [--prompts N]   (default: all configs, the 4 E2E prompts)
"""
import functools
import math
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
import models.vpu_ops as O  # noqa: E402
from models.llama32_1b import (load_tokenizer, tokenize, rmsnorm_exact, EXACT_TOKEN_IDS, transformer_block_w8a8_hw,  # noqa: E402
                                load_layer_weights, load_w8a8_layer_weights, compute_llama3_inv_freq, rope_cos_sin,
                                apply_rope, N_LAYERS, N_HEADS, N_KV_HEADS, HEAD_DIM, CKPT_W8A8, CKPT_FP16)
from models.vpu_softmax_attn import attention_exact_fast  # noqa: E402
from prompts import E2E_PROMPTS, CAL_PROMPTS  # noqa: E402

CACHE = os.path.join(ROOT, "tools", "data", "llama32_1b", "cache")


def fp16_logits(ids, w16, embed16, fnorm16):
    x = embed16[ids]; S = len(ids)
    cos, sin = rope_cos_sin(np.arange(S), compute_llama3_inv_freq())
    for L in range(N_LAYERS):
        w = w16[L]
        xn = np.stack([rmsnorm_exact(x[i], w["ln1"]) for i in range(S)])
        q = (xn @ w["Wq"].T).reshape(S, N_HEADS, HEAD_DIM); k = (xn @ w["Wk"].T).reshape(S, N_KV_HEADS, HEAD_DIM)
        v = (xn @ w["Wv"].T).reshape(S, N_KV_HEADS, HEAD_DIM)
        q = np.stack([apply_rope(q[s], cos[s], sin[s]) for s in range(S)]); k = np.stack([apply_rope(k[s], cos[s], sin[s]) for s in range(S)])
        x1 = x + attention_exact_fast(q, k, v).reshape(S, -1) @ w["Wo"].T
        xn2 = np.stack([rmsnorm_exact(x1[i], w["ln2"]) for i in range(S)])
        g = xn2 @ w["Wgate"].T; u = xn2 @ w["Wup"].T
        x = x1 + ((g / (1 + np.exp(-g))) * u) @ w["Wdown"].T
    return rmsnorm_exact(x[-1], fnorm16) @ embed16.T


def static_gains(K, exclude_prompt):
    """Per-layer static SwiGLU gain from the calibration prompts' largest |prod| (leave the eval prompt out)."""
    acts = pickle.load(open(os.path.join(CACHE, "acts.pkl"), "rb"))
    total = K.sw_frac_w + 4; out = []
    for L in range(N_LAYERS):
        m = 1.0
        for d in acts:
            if d["prompt"] in CAL_PROMPTS and d["prompt"] != exclude_prompt:
                g = d["layers"][L]["gate"].astype(np.float64); u = d["layers"][L]["up"].astype(np.float64)
                us = np.max(np.abs(u), axis=1, keepdims=True) / 127.0
                m = max(m, float(np.max(np.abs(O.swiglu_prod(np.clip(np.round(g * 16), -128, 127).astype(np.int8),
                                                             np.clip(np.round(u / us), -128, 127).astype(np.int8), K)))))
        out.append(O.static_gain(m, total))
    return out


SHIPPED = {"rms": O.Knobs(ln_mode="shipped", rms_k=0, rms_inv_bits=0, rms_dynamic_shift=False, rms_round=False),
           "sw": O.Knobs(ln_mode="shipped", sw_frac_w=4, sw_scratch_bits=8, sw_gain="none"),
           "att": O.Knobs(ln_mode="shipped")}


def _val(field, v):
    d = O.Knobs.__dataclass_fields__[field].default
    if v == "None":
        return None
    if isinstance(d, bool):
        return v == "True"
    if isinstance(d, int) or d is None:
        return int(v)
    return v


def get_config(name):
    """Returns (op, Knobs): op = 'all' (all three operators on the shared datapath), or 'rms' | 'sw' | 'att' (only that
    operator replaced, the others exact). None = all exact. Spec: 'rms:' + comma-separated knob=value overrides of the
    recommended config, or 'rms:shipped' for the as-shipped operator."""
    if name == "exact":
        return "all", None
    if name in ("recommended", "fallback"):
        return "all", {"recommended": O.RECOMMENDED, "fallback": O.FALLBACK}[name]
    op, _, rest = name.partition(":")
    K = O.RECOMMENDED
    if rest.startswith("shipped"):                       # 'rms:shipped' or 'rms:shipped+knob=v,...' (add-one-in from shipped)
        K = SHIPPED[op]
        rest = rest[len("shipped"):].lstrip("+")
    for kv in filter(None, rest.split(",")):
        k, v = kv.split("=")
        K = O.with_(K, **{k: _val(k, v)})
    return op, K


def main():
    names = [a for a in sys.argv[1:] if not a.startswith("--")] or ["exact", "recommended", "fallback"]
    tok = load_tokenizer()
    with safe_open(os.path.join(CKPT_W8A8, "model.safetensors"), framework="pt") as f:
        embed = f.get_tensor("model.embed_tokens.weight").float().numpy(); fnorm = f.get_tensor("model.norm.weight").float().numpy()
        lm = f.get_tensor("lm_head.weight").float().numpy()
    with safe_open(os.path.join(CKPT_FP16, "model.safetensors"), framework="pt") as f:
        embed16 = f.get_tensor("model.embed_tokens.weight").float().numpy(); fnorm16 = f.get_tensor("model.norm.weight").float().numpy()
    w16 = [load_layer_weights(L, CKPT_FP16) for L in range(N_LAYERS)]
    w8 = [load_w8a8_layer_weights(L) for L in range(N_LAYERS)]
    rms = lambda K: (lambda xi, wi, ti: rmsnorm_exact(xi, wi) if ti in EXACT_TOKEN_IDS else O.rmsnorm(xi, wi, K))
    res = {n: [] for n in names}
    for prompt in E2E_PROMPTS:
        ids = tokenize(tok, prompt)
        l16 = fp16_logits(ids, w16, embed16, fnorm16); tid = int(np.argmax(l16))
        print(f"\n{prompt!r}: fp16 next={tok.decode([tid])!r}", flush=True)
        for name in names:
            op, K = get_config(name); t0 = time.time(); x = embed[ids]
            sg = static_gains(K, prompt) if (K is not None and K.sw_gain == "static") else None
            use = lambda o: K is not None and op in ("all", o)             # is operator o on the shared datapath?
            for L in range(N_LAYERS):
                kw = dict(attn_fn=functools.partial(O.attention, K=K) if use("att") else attention_exact_fast)
                if use("rms"): kw["rmsnorm_impl"] = rms(K)
                else: kw["exact_rmsnorm"] = True
                if use("sw"): kw["swiglu_fn"] = functools.partial(O.swiglu, K=K, static_e=sg[L] if sg else 0)
                else: kw["exact_silu"] = True
                x = transformer_block_w8a8_hw(x, ids, w8[L], **kw)
            xn = rms(K)(x[-1], fnorm, ids[-1]) if use("rms") else rmsnorm_exact(x[-1], fnorm)
            lg = xn @ lm.T; nid = int(np.argmax(lg))
            c = float(np.corrcoef(lg, l16)[0, 1]); rr = float(np.sqrt(np.mean((lg - l16) ** 2)) / np.sqrt(np.mean(l16 ** 2)))
            t5 = len(set(np.argsort(lg)[-5:]) & set(np.argsort(l16)[-5:]))
            res[name].append((c, rr, t5, nid == tid))
            print(f"  {name:34s}: corr={c:.4f} logit_rel_rmse={rr:.3f} top5={t5}/5 next={tok.decode([nid])!r:10s} match={nid == tid} ({time.time()-t0:.0f}s)", flush=True)
    print("\nsummary over the %d prompts (mean corr / mean logit_rel_rmse / mean top5 / token matches):" % len(E2E_PROMPTS))
    for n in names:
        r = np.array([[a, b, c, d] for a, b, c, d in res[n]], dtype=float)
        print(f"  {n:34s}: {r[:,0].mean():.4f} / {r[:,1].mean():.3f} / {r[:,2].mean():.1f} / {int(r[:,3].sum())}/{len(r)}")


if __name__ == "__main__":
    main()
