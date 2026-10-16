#!/usr/bin/env python3
"""
scripts/llama32_1b/calibrate_llama.py — Derive per-layer INT8 requantizer
scales for the Llama-3.2-1B hardware-faithful pipeline (docs/llama_fpga_plan.md
§5 Step 5).

Same methodology as tools/scripts/vit_tiny/calibrate_vit_tiny.py, ported (not
copied): run a calibration SET of real prompts through the exact float model,
record each requantizer point's true activation distribution, and derive a
FIXED scale per point -- replacing the oracle (single-input, re-derived every
call) scales used in Steps 2-7 of the software PoC to isolate primitive
correctness from calibration quality.

Real prompts, not synthetic/random token ids: ViT-Tiny's calibration bug
(docs/vit_inference_completion_plan.md) was calibrating on uniform random
noise images, whose activation statistics were systematically unrepresentative
of real photos even though each derived scale "looked reasonable" in
isolation. The analogous mistake here would be calibrating on random token
ids -- a real LLM's activation distribution for an incoherent token sequence
is not representative of what it does on real language.

Percentile convention (matches calibrate_vit_tiny.py's process_linear):
  - Q/K/V projections: literal max (100th percentile), not 99.9th. ViT-Tiny
    found the attention score dot product disproportionately sensitive to
    exactly the channels a percentile-tail scale clips (0.106% of Q values
    clipping collapsed attention correlation from ~1.0 to 0.54) -- same
    reasoning applies to GQA's per-head Q/K/V here.
  - o_proj / up_proj / down_proj / final logits: 99.9th percentile (ordinary
    activations, not score-sensitive -- a full max would let one calibration
    prompt's single outlier set every other prompt's effective precision).
  - gate_proj: NOT calibrated -- SWIGLU_Q44_SCALE is a fixed hardware domain,
    not a free scale (see llama32_1b.py).
  - Attention's own output scale: NOT calibrated -- ANALYTIC (see
    gqa_causal_attention_hw's docstring), needs no calibration data at all.

SmoothQuant (docs/llama_fpga_plan.md §5's depth-collapse finding): real
per-channel calibration alone didn't stop accuracy collapsing to noise by
layer 7-10 of 16, even though every primitive was individually well
calibrated. Diagnosis: linear_hw() quantizes its activation INPUT with one
PER-TENSOR dynamic scale (max(|x|)/127 over the whole vector) -- exactly
the setup SmoothQuant targets, where a few consistently-large channels set
that one scale and crush every other channel's precision. SmoothQuant
migrates this difficulty into the weight matrix instead, via a per-channel
factor s: x' = x/s, W' = W*s (broadcast over the shared axis) is an EXACT
algebraic identity (x'@W'^T == x@W^T) applied BEFORE quantization, so it
changes nothing mathematically -- only how finely int8 captures each input
channel's range relative to its own paired weight column's range.
s_j = max(|x_j|)^alpha / max(|W[:,j]|)^(1-alpha), alpha=0.5 (the paper's
default, splitting the rebalancing evenly between activation and weight).

Four smoothing groups per layer (computed from this calibration pass):
  - s1: x_norm1's input to Q/K/V (joint -- one s1 shared by all three,
    folded into ln1's own gamma: ln1' = ln1/s1, zero extra runtime cost).
  - s2: x_norm2's input to gate/up (joint, folded into ln2's gamma).
  - s_o: attention output's input to o_proj (not a norm's output -- no
    gamma to fold into, applied as an explicit divide at runtime).
  - s_down: ffn_h's input to down_proj (same, explicit divide).
Does NOT affect gate_proj's own FIXED SWIGLU_Q44_SCALE output target --
smoothing is exact before quantization, so gate_exact's real value (hence
its output range) is unchanged, only its input/weight split is.

Usage:
  python3 tools/scripts/llama32_1b/calibrate_llama.py
Outputs:
  tools/data/llama32_1b/calib_scales.npz
"""
import math
import os
import sys

import numpy as np
import torch
from safetensors import safe_open

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from models.llama32_1b import (load_tokenizer, tokenize, load_embedding_table, embed_tokens,  # noqa: E402
                                rmsnorm_exact, load_layer_weights, compute_llama3_inv_freq,
                                rope_cos_sin, apply_rope, causal_attention_exact,
                                N_LAYERS, N_HEADS, N_KV_HEADS, HEAD_DIM)

CKPT = os.path.join(ROOT, "tools/data/llama32_1b/hf_checkpoints/fp16")
OUT_PATH = os.path.join(ROOT, "tools/data/llama32_1b/calib_scales.npz")

# A small, deliberately diverse calibration set -- factual statements,
# questions, instructions, multi-clause sentences -- covering the kind of
# real language distribution this model was actually trained on. Not
# exhaustive (a software PoC, not a production calibration set), but a real
# attempt at representative text, per the ViT-Tiny lesson above.
CALIB_PROMPTS = [
    "The capital of France is",
    "Water boils at a temperature of",
    "In 1969, the first humans landed on",
    "The quick brown fox jumps over the lazy",
    "To bake a loaf of bread, you first need to",
    "The theory of relativity was developed by",
    "She opened the door and found",
    "Please summarize the following paragraph in one sentence:",
    "What is the square root of",
    "The stock market fell sharply after",
    "Photosynthesis is the process by which plants",
    "He picked up the phone and said,",
]


def _percentile_max(values: np.ndarray, p: float = 99.9) -> float:
    return float(np.percentile(np.abs(values), p))


def _percentile_max_per_head(values: np.ndarray, n_heads: int, p: float) -> np.ndarray:
    """values: (n_samples, n_heads*head_dim) -> (n_heads*head_dim,), one
    scale repeated per head (same convention as llama32_1b.per_head_scale)."""
    v = values.reshape(values.shape[0], n_heads, HEAD_DIM)
    head_max = np.percentile(np.abs(v), p, axis=(0, 2))
    return np.repeat(head_max, HEAD_DIM)


def _percentile_max_per_channel(values: np.ndarray, p: float = 99.9) -> np.ndarray:
    """values: (n_samples, n_channels) -> (n_channels,) -- per-channel
    activation statistic for SmoothQuant's s_j (99.9th, not literal max:
    this feeds a STATIC per-channel factor shared by every future input,
    not a dynamic per-call scale, so one calibration prompt's single
    extreme outlier -- e.g. BOS's 198.8 kurtosis, docs/llama_fpga_plan.md
    §8 -- should not get to set it unilaterally)."""
    return np.percentile(np.abs(values), p, axis=0)


def smoothquant_scale(x_absmax: np.ndarray, w_colmax: np.ndarray, alpha: float = 0.5,
                       eps: float = 1e-5) -> np.ndarray:
    """s_j = max(|x_j|)^alpha / max(|W[:,j]|)^(1-alpha) -- see module
    docstring. alpha=0.5 is the SmoothQuant paper's default (even split)."""
    x_absmax = np.maximum(x_absmax, eps)
    w_colmax = np.maximum(w_colmax, eps)
    return (x_absmax ** alpha) / (w_colmax ** (1.0 - alpha))


def calibrate(prompts: list = CALIB_PROMPTS) -> dict:
    tok = load_tokenizer()
    embed = load_embedding_table()
    with safe_open(os.path.join(CKPT, "model.safetensors"), framework="pt") as f:
        final_norm_w = f.get_tensor("model.norm.weight").to(torch.float32).numpy()
    all_w = [load_layer_weights(L) for L in range(N_LAYERS)]
    inv_freq = compute_llama3_inv_freq()

    # Per-layer pools, across ALL calibration prompts and ALL positions.
    pool_q = [[] for _ in range(N_LAYERS)]
    pool_k = [[] for _ in range(N_LAYERS)]
    pool_v = [[] for _ in range(N_LAYERS)]
    pool_o = [[] for _ in range(N_LAYERS)]
    pool_up = [[] for _ in range(N_LAYERS)]
    pool_down = [[] for _ in range(N_LAYERS)]
    pool_logits = []
    # SmoothQuant INPUT pools (the four smoothing groups -- see module docstring).
    pool_xnorm1 = [[] for _ in range(N_LAYERS)]
    pool_attnout = [[] for _ in range(N_LAYERS)]
    pool_xnorm2 = [[] for _ in range(N_LAYERS)]
    pool_ffnh = [[] for _ in range(N_LAYERS)]

    print(f"[calibrate] running {len(prompts)} calibration prompts through the exact float model...")
    for p_idx, prompt in enumerate(prompts):
        ids = tokenize(tok, prompt)
        seq_len = len(ids)
        x = embed_tokens(embed, ids)
        cos, sin = rope_cos_sin(np.arange(seq_len), inv_freq)

        for L in range(N_LAYERS):
            w = all_w[L]
            x_norm1 = np.stack([rmsnorm_exact(x[i], w["ln1"]) for i in range(seq_len)])
            pool_xnorm1[L].append(x_norm1.copy())
            q = (x_norm1 @ w["Wq"].T).reshape(seq_len, N_HEADS, HEAD_DIM)
            k = (x_norm1 @ w["Wk"].T).reshape(seq_len, N_KV_HEADS, HEAD_DIM)
            v = (x_norm1 @ w["Wv"].T).reshape(seq_len, N_KV_HEADS, HEAD_DIM)
            pool_q[L].append(q.reshape(seq_len, -1).copy())
            pool_k[L].append(k.reshape(seq_len, -1).copy())
            pool_v[L].append(v.reshape(seq_len, -1).copy())

            q_r = np.stack([apply_rope(q[s], cos[s], sin[s]) for s in range(seq_len)])
            k_r = np.stack([apply_rope(k[s], cos[s], sin[s]) for s in range(seq_len)])
            attn = causal_attention_exact(q_r, k_r, v)
            attn_flat = attn.reshape(seq_len, -1)
            pool_attnout[L].append(attn_flat.copy())
            o = attn_flat @ w["Wo"].T
            pool_o[L].append(o.ravel().copy())
            x1 = x + o

            x_norm2 = np.stack([rmsnorm_exact(x1[i], w["ln2"]) for i in range(seq_len)])
            pool_xnorm2[L].append(x_norm2.copy())
            gate = x_norm2 @ w["Wgate"].T
            up = x_norm2 @ w["Wup"].T
            pool_up[L].append(up.ravel().copy())
            ffn = (gate / (1.0 + np.exp(-gate))) * up
            pool_ffnh[L].append(ffn.copy())
            ffn_out = ffn @ w["Wdown"].T
            pool_down[L].append(ffn_out.ravel().copy())
            x = x1 + ffn_out

        x_final_norm = rmsnorm_exact(x[-1], final_norm_w)
        logits = x_final_norm @ embed.T
        pool_logits.append(logits.copy())
        print(f"  [{p_idx+1}/{len(prompts)}] {prompt!r} (seq_len={seq_len})")

    calib_layers = []
    for L in range(N_LAYERS):
        w = all_w[L]
        q_cat = np.concatenate(pool_q[L], axis=0)
        k_cat = np.concatenate(pool_k[L], axis=0)
        v_cat = np.concatenate(pool_v[L], axis=0)
        o_cat = np.concatenate(pool_o[L])
        up_cat = np.concatenate(pool_up[L])
        down_cat = np.concatenate(pool_down[L])

        q_scale = _percentile_max_per_head(q_cat, N_HEADS, 100.0) / 127.0
        k_scale = _percentile_max_per_head(k_cat, N_KV_HEADS, 100.0) / 127.0
        v_scale = _percentile_max_per_head(v_cat, N_KV_HEADS, 100.0) / 127.0
        o_scale = _percentile_max(o_cat, 99.9) / 127.0
        up_scale = _percentile_max(up_cat, 99.9) / 127.0
        down_scale = _percentile_max(down_cat, 99.9) / 127.0

        # SmoothQuant scales -- activation side from this calibration run,
        # weight side (column max over ALL output rows) straight from the
        # already-loaded raw weights, no calibration data needed for that
        # half (see module docstring).
        xnorm1_cat = np.concatenate(pool_xnorm1[L], axis=0)
        attnout_cat = np.concatenate(pool_attnout[L], axis=0)
        xnorm2_cat = np.concatenate(pool_xnorm2[L], axis=0)
        ffnh_cat = np.concatenate(pool_ffnh[L], axis=0)

        qkv_colmax = np.max(np.stack([np.max(np.abs(w["Wq"]), axis=0),
                                       np.max(np.abs(w["Wk"]), axis=0),
                                       np.max(np.abs(w["Wv"]), axis=0)]), axis=0)
        s1 = smoothquant_scale(_percentile_max_per_channel(xnorm1_cat), qkv_colmax)

        gateup_colmax = np.max(np.stack([np.max(np.abs(w["Wgate"]), axis=0),
                                          np.max(np.abs(w["Wup"]), axis=0)]), axis=0)
        s2 = smoothquant_scale(_percentile_max_per_channel(xnorm2_cat), gateup_colmax)

        s_o = smoothquant_scale(_percentile_max_per_channel(attnout_cat),
                                 np.max(np.abs(w["Wo"]), axis=0))
        s_down = smoothquant_scale(_percentile_max_per_channel(ffnh_cat),
                                    np.max(np.abs(w["Wdown"]), axis=0))

        calib_layers.append(dict(q_scale=q_scale, k_scale=k_scale, v_scale=v_scale,
                                  o_scale=o_scale, up_scale=up_scale, down_scale=down_scale,
                                  s1=s1, s2=s2, s_o=s_o, s_down=s_down))
        print(f"  layer {L:2d}: q=[{q_scale.min():.4f}..{q_scale.max():.4f}] "
              f"k=[{k_scale.min():.4f}..{k_scale.max():.4f}] v=[{v_scale.min():.4f}..{v_scale.max():.4f}] "
              f"o={o_scale:.4f} up={up_scale:.4f} down={down_scale:.4f}  "
              f"s1=[{s1.min():.3f}..{s1.max():.3f}] s2=[{s2.min():.3f}..{s2.max():.3f}] "
              f"s_o=[{s_o.min():.3f}..{s_o.max():.3f}] s_down=[{s_down.min():.3f}..{s_down.max():.3f}]")

    logits_cat = np.concatenate([l.ravel() for l in pool_logits])
    final_logit_scale = _percentile_max(logits_cat, 99.9) / 127.0
    print(f"  final_logit_scale={final_logit_scale:.4f}")

    return calib_layers, final_logit_scale


def save(calib_layers: list, final_logit_scale: float, out_path: str = OUT_PATH) -> None:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    flat = {"final_logit_scale": np.float64(final_logit_scale)}
    for L, c in enumerate(calib_layers):
        for k, v in c.items():
            flat[f"L{L}_{k}"] = np.asarray(v, dtype=np.float64)
    np.savez(out_path, **flat)
    print(f"[calibrate] wrote {out_path}")


def load(path: str = OUT_PATH):
    data = np.load(path)
    final_logit_scale = float(data["final_logit_scale"])
    calib_layers = []
    for L in range(N_LAYERS):
        c = {}
        for k in ("q_scale", "k_scale", "v_scale", "o_scale", "up_scale", "down_scale",
                  "s1", "s2", "s_o", "s_down"):
            v = data[f"L{L}_{k}"]
            c[k] = float(v) if v.ndim == 0 else v
        calib_layers.append(c)
    return calib_layers, final_logit_scale


if __name__ == "__main__":
    calib_layers, final_logit_scale = calibrate()
    save(calib_layers, final_logit_scale)
