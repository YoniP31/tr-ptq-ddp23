"""tools/models/llama32_1b.py -- Llama-3.2-1B-Instruct golden model, built up
incrementally per docs/llama/overview.md (one hardware-emulation function
introduced and validated against the fp16 checkpoint at a time, same
methodology as vit_tiny.py).

Step 1 (this file, so far): tokenizer + embedding lookup. No hardware
functions yet -- establishes ground-truth input for every later step.

Dependencies: `tokenizers` (pip-installed this session; not present by
default -- see tools/data/llama32_1b/hf_checkpoints/README or ask if missing).
Weights live in tools/data/llama32_1b/hf_checkpoints/{fp16,int8_w8a8}/
(downloaded separately, not committed to git -- see docs/llama/overview.md).
"""
import math
import os
import sys

import numpy as np
import torch
from safetensors import safe_open
from tokenizers import Tokenizer

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
CKPT_FP16 = os.path.join(ROOT, "tools", "data", "llama32_1b", "hf_checkpoints", "fp16")
CKPT_W8A8 = os.path.join(ROOT, "tools", "data", "llama32_1b", "hf_checkpoints", "int8_w8a8")

sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import tr_vpu_model as _vpu  # noqa: E402
from infra.quant import matmul_q  # noqa: E402
from infra.tr_math_hw import swiglu_hw_bestfit  # noqa: E402
from models.flash_attn import FlashAttnCfg, flash_attn_query  # noqa: E402

# SwiGLU's SiLU stage is NOT scale-invariant (unlike RMSNorm) -- its
# nonlinearity is baked into a fixed Q4.4 domain (real range +-7.9375), so
# the gate-proj input MUST be quantized at exactly this scale, not a free
# oracle scale. Checked first (docs/llama/overview.md Step 2): this
# model's real gate_proj output fits comfortably within that range (100%
# within +-7.9 across the tokens tested, max absmax 6.97) -- no
# RMSNorm-width-style surprise here.
SWIGLU_Q44_SCALE = 1.0 / 16.0

# From config.json -- see docs/llama/overview.md
HIDDEN_SIZE = 2048
INTERMEDIATE_SIZE = 8192
N_LAYERS = 16
N_HEADS = 32
N_KV_HEADS = 8
HEAD_DIM = 64
VOCAB_SIZE = 128256
ROPE_THETA = 500000.0
RMS_EPS = 1e-5
# llama3 RoPE scaling (config.json's rope_scaling block).
ROPE_FACTOR = 32.0
ROPE_LOW_FREQ_FACTOR = 1.0
ROPE_HIGH_FREQ_FACTOR = 4.0
ROPE_ORIG_MAX_POS = 8192
BOS_TOKEN_ID = 128000  # <|begin_of_text|> -- see EXACT_TOKEN_IDS below

# Tokens whose embedding never depends on context (the embedding table row
# is the same every single time) and whose RMSNorm lands in the sign-guarded
# "growth" branch's coarser reciprocal approximation due to extreme outlier
# kurtosis (measured: 198.8 vs ~3 for ordinary content tokens) -- cheap fix
# from docs/llama/overview.md: compute these in exact float once instead
# of through the approximate hardware pipeline every time. Confirmed this
# matters beyond RMSNorm alone: some attention heads are strong BOS
# "attention-sink" heads (measured up to 99.3% softmax weight on position 0),
# so BOS's own error dominates their entire output regardless of query
# position, not just position 0's. Only BOS checked/confirmed so far.
EXACT_TOKEN_IDS = {BOS_TOKEN_ID}


def load_tokenizer(ckpt_dir: str = CKPT_FP16) -> Tokenizer:
    return Tokenizer.from_file(os.path.join(ckpt_dir, "tokenizer.json"))


def tokenize(tok: Tokenizer, prompt: str) -> list:
    """Encode with explicit BOS handling. The tokenizer.json's own
    post-processor already prepends <|begin_of_text|> (confirmed by direct
    test), so this only adds it if that's ever NOT the case -- avoids a
    silent double-BOS bug if the tokenizer asset changes."""
    bos_id = tok.token_to_id("<|begin_of_text|>")
    ids = tok.encode(prompt).ids
    if not ids or ids[0] != bos_id:
        ids = [bos_id] + ids
    return ids


def load_embedding_table(ckpt_dir: str = CKPT_FP16) -> np.ndarray:
    """(vocab_size, hidden_size) float32. Stored as BF16 in the safetensors
    file -- numpy has no native bf16, so load via torch and convert.
    Tied embeddings (config.json: tie_word_embeddings=true): this same
    table is also the LM head's weight, transposed, at the output end."""
    with safe_open(os.path.join(ckpt_dir, "model.safetensors"), framework="pt") as f:
        embed_bf16 = f.get_tensor("model.embed_tokens.weight")
    return embed_bf16.to(torch.float32).numpy()


def embed_tokens(embed_table: np.ndarray, token_ids: list) -> np.ndarray:
    """(seq_len, hidden_size) float32."""
    return embed_table[token_ids]


def rmsnorm_exact(x_real: np.ndarray, weight: np.ndarray) -> np.ndarray:
    """True float RMSNorm -- the reference everything else in this module
    is validated against. Also doubles as the cheap fix for EXACT_TOKEN_IDS
    (see its comment): for those tokens, use this directly instead of
    rmsnorm_hw_wide()."""
    rms = np.sqrt(np.mean(x_real.astype(np.float64) ** 2) + RMS_EPS)
    return (x_real / rms) * weight


def rmsnorm_pipeline(x_real: np.ndarray, weight: np.ndarray, token_id: int) -> np.ndarray:
    """Dispatches to rmsnorm_exact for EXACT_TOKEN_IDS (BOS and similar --
    see its comment), rmsnorm_hw_wide otherwise. Use this instead of calling
    rmsnorm_hw_wide directly once token identity is available."""
    if token_id in EXACT_TOKEN_IDS:
        return rmsnorm_exact(x_real, weight)
    return rmsnorm_hw_wide(x_real, weight)


def rmsnorm_hw_wide(x_real: np.ndarray, weight: np.ndarray, frac_w: int = 4) -> np.ndarray:
    """Hardware-faithful RMSNorm at an arbitrary width N (LLaMA uses 2048),
    NOT a direct call to the compiled rmsnorm_hw() -- that function is
    hardwired for N=8 (tr_soc_ctrl_int.sv's RM_P1..P4 bakes in
    CONST_LN_SQRT_N=round(0.5*ln(8)*16) as a fixed localparam). Composing
    N=8 calls over 256 independent groups would give 256 wrong, locally-
    normalized results, not one globally-correct RMSNorm.

    A first attempt generalized the existing design's own approach (ln(SUM
    of squares), then add +0.5*ln(N) afterward via tr_vpu_model.rmsnorm_model's
    const_value) -- this FAILS at N=2048: ln(S) for a 2048-wide sum is
    naturally ~11-15 in magnitude, which overflows ln_eval's own Q4.4 OUTPUT
    range (+-127 codes = +-7.94 real) regardless of W_MAC width (verified:
    W_MAC=16 vs 24 gave byte-identical, equally-wrong results -- the
    bottleneck is downstream of the W_MAC cast on S, at ln()'s own output
    clamp). Measured RMSE in that regime: ~70-110% of signal.

    The fix implemented here: divide by N (via an extra log2(N)-bit shift)
    BEFORE calling ln(), i.e. compute ln(MEAN of squares) instead of
    ln(SUM of squares). This keeps ln()'s input in the same bounded range
    N=8 was designed for, and eliminates the need for the additive
    +0.5*ln(N) correction entirely -- cleaner than the original N=8
    design, and the only version that generalizes. Measured RMSE after
    this fix: ~1.5-17% of signal RMS, corr 0.999+, for 5/6 test tokens.
    Real hardware would need this as a genuine RTL change (an extra
    configurable pre-shift before the ln call) to run this width in one
    opcode -- not how RM_P1..P4 is built today. See
    docs/llama/overview.md.

    One real, separate limitation this does NOT fix: when mean(x^2) < 1
    (the "growth" regime, needing the sign-guarded reciprocal-of-exp
    approximation), accuracy is measurably worse (one test token: corr
    0.86, RMSE ~51% of signal) -- a known, pre-existing coarser-precision
    path, not introduced by this function (see
    rmsnorm_hw_model_signguard_fixed's own comments in tr_math_model.hpp).

    x_real: (n,) float32 real-valued residual-stream vector for ONE token.
    weight: (n,) float32 RMSNorm gamma.
    Returns (n,) float64: hardware-faithful RMSNorm(x) * weight.
    """
    n = x_real.shape[0]
    log2n = int(round(math.log2(n)))
    assert 1 << log2n == n, "rmsnorm_hw_wide assumes a power-of-2 width"

    in_scale = np.max(np.abs(x_real)) / 127.0
    x_code = np.clip(np.round(x_real / in_scale), -128, 127).astype(np.int64)

    anchors = _vpu.exp_anchor_table(8, 8)
    S = int(np.sum(x_code ** 2))
    mean_shifted = (S >> (frac_w + log2n)) & 0xFFFFFFFF
    log_s = _vpu.ln_eval(mean_shifted, frac_w, 2 * frac_w)
    reg_scalar_log = -(log_s >> 1)
    ctrl = max(-(1 << (2 * frac_w - 1)), min((1 << (2 * frac_w - 1)) - 1, reg_scalar_log))
    was_positive = ctrl > 0
    guarded = -ctrl if was_positive else ctrl
    E = _vpu.exp_eval(guarded, frac_w, anchors, 8, 3)
    inv_rms = E if not was_positive else round((1 << (2 * frac_w)) / max(E, 1))
    inv_rms = max(0, min((1 << (2 * frac_w - 1)) - 1, inv_rms))

    y_code = np.clip((x_code * inv_rms) >> frac_w, -(1 << 7), (1 << 7) - 1)
    y_real = y_code.astype(np.float64) / (1 << frac_w)
    return y_real * weight


def ln_eval_fix1(xq: int, bits: int, out_bits: int) -> int:
    """tr_vpu_model.ln_eval with the x0.6875 multiply realized as ONE rounded
    multiply-shift ((k*11+8)>>4) instead of three independently floored shifts
    (docs/llama/overview.md)."""
    if xq <= 0:
        return 0
    msb = xq.bit_length() - 1
    aq = msb - bits
    width = xq.bit_length()
    if width - 1 - bits < 0:
        k1 = xq << (bits + 1 - width)
    else:
        k1 = (xq >> (width - 1 - bits)) & ((1 << (bits + 1)) - 1)
    k = k1 + ((aq - 1) << bits)
    yq = (k * 11 + 8) >> 4
    lo, hi = -(1 << (out_bits - 1)), (1 << (out_bits - 1)) - 1
    return max(lo, min(hi, yq))


def rmsnorm_hw_wide_v2(x_real: np.ndarray, weight: np.ndarray, frac_w: int = 4,
                        mean_extra_bits: int = 3, anchor_q_bits: int = 8,
                        w_mac: int = 16) -> np.ndarray:
    """rmsnorm_hw_wide with the fixes found by docs/llama/overview.md's
    RMSNorm study (real-data median rel-RMSE 23.7% -> ~4.4%, floor 2.1%):

    1. DYNAMIC OUTPUT SHIFT (the big one). The old output was Q4.4 int8,
       i.e. clipped to |x/rms| <= 8, but 82% of real tokens have elements
       beyond that (massive-activation channels, median max |x/rms| = 12.9).
       max|x_code| == 127 by construction, so the output max is known from
       inv_rms alone: shift by bit_length(inv_rms) instead of a fixed frac_w
       and report y at a per-token power-of-two scale (the following matmul
       re-quantizes dynamically per token anyway).
    2. inv_rms carried WIDE (exp_eval_raw, +anchor_q_bits fractional bits)
       instead of truncated to 4 bits -- only possible once (1) removed the
       fixed output Q format.
    3. ln_eval_fix1 (one rounded multiply) and mean_extra_bits extra
       fractional bits of the mean fed to ln (mean_shifted used to be a tiny
       integer, 1..7, with 1-3 bits of information), plus a rounded halving.
    w_mac: width of the ln backbone input bus (tr_nonlinear_vpu W_MAC=16).
    The RTL saturates (not wraps) the shifted sum of squares at the W_MAC-bit
    unsigned max before it enters ln (rms_s_sat); modelled here on the mean
    fed to ln. With the log2N pre-shift it cannot trigger for k <= 6 (worst case
    13 bits at k=3); at k >= 7 it triggers only for worst-case flat vectors, and
    never for any of 1760 real token vectors checked. None disables the cast.
    Returns (n,) float64 = rmsnorm(x) * weight."""
    n = x_real.shape[0]
    log2n = int(round(math.log2(n)))
    assert 1 << log2n == n, "legacy rmsnorm model assumes a power-of-2 width (see vpu_ops.rms_corr for the production flow)"
    k = mean_extra_bits
    in_scale = np.max(np.abs(x_real)) / 127.0
    x_code = np.clip(np.round(x_real / in_scale), -128, 127).astype(np.int64)
    anchors = _vpu.exp_anchor_table(8, anchor_q_bits)

    S = int(np.sum(x_code ** 2))
    shift = frac_w + log2n - k
    mk = ((S + (1 << (shift - 1))) >> shift) & 0xFFFFFFFF
    if w_mac is not None:
        mk = min(mk, (1 << w_mac) - 1)  # rms_s_sat: saturate at the W_MAC-bit unsigned max
    lsk = ln_eval_fix1(mk, frac_w + k, 2 * (frac_w + k))
    log_s = (lsk + (1 << (k - 1))) >> k if k > 0 else lsk
    ctrl = max(-(1 << (2 * frac_w - 1)), min((1 << (2 * frac_w - 1)) - 1, -((log_s + 1) >> 1)))
    was_positive = ctrl > 0
    guarded = -ctrl if was_positive else ctrl
    e_raw = _vpu.exp_eval_raw(guarded, frac_w, anchors, anchor_q_bits, 3)
    inv = (1 << (2 * frac_w + 2 * anchor_q_bits)) // max(e_raw, 1) if was_positive else e_raw

    sh = max(1, int(inv).bit_length())
    y_code = np.clip((x_code * inv + (1 << (sh - 1))) >> sh, -128, 127)
    return y_code.astype(np.float64) * (2.0 ** sh / (256.0 * (1 << anchor_q_bits))) * weight


def rmsnorm_pipeline_v2(x_real: np.ndarray, weight: np.ndarray, token_id: int) -> np.ndarray:
    """rmsnorm_pipeline (exact float for EXACT_TOKEN_IDS) on top of rmsnorm_hw_wide_v2."""
    if token_id in EXACT_TOKEN_IDS:
        return rmsnorm_exact(x_real, weight)
    return rmsnorm_hw_wide_v2(x_real, weight)


def quantize_weight_per_row(W: np.ndarray, n_bits: int = 127):
    """Per-output-row (per-channel) INT8 weight quantization -- the
    convention validated on ViT-Tiny's Q/K/V projections (a single
    per-tensor scale was the dominant cause of forward_int8() scoring 0%
    top-1; see docs/vit/accuracy-findings.md)."""
    row_scale = np.max(np.abs(W), axis=1) / n_bits
    row_scale[row_scale == 0] = 1.0
    W_i8 = np.clip(np.round(W / row_scale[:, None]), -128, 127).astype(np.int8)
    return W_i8, row_scale


def _derive_mult_shift(ratio: np.ndarray, shift: int = 20):
    """quant()'s (acc*mult)>>>shift convention: mult/2^shift ~= ratio."""
    ratio = np.asarray(ratio)
    mult = np.clip(np.round(ratio * (1 << shift)), -(1 << 31), (1 << 31) - 1).astype(np.int64)
    return mult, np.full(ratio.shape, shift, dtype=np.int64)


def linear_hw(x_real: np.ndarray, W_real: np.ndarray, out_scale: float, x_scale: float = None):
    """Hardware-faithful linear projection (Q/K/V/O-proj, gate/up/down-proj,
    LM head all use this): matmul_q (the same tiled int8 matmul primitive
    already proven on ViT-Tiny) with per-row weight quantization.

    out_scale must be supplied by the caller -- this function does not
    pick one itself. For now (software PoC, pre-calibration) callers use
    an oracle scale derived from the float reference, to isolate "is the
    matmul primitive composition correct" from "is the calibration good"
    (real calibration is docs/llama/overview.md Step 5).
    """
    W_i8, w_row_scale = quantize_weight_per_row(W_real)
    x_scale = x_scale if x_scale is not None else np.max(np.abs(x_real)) / 127.0
    x_i8 = np.clip(np.round(x_real / x_scale), -128, 127).astype(np.int8)

    mult, shift = _derive_mult_shift((x_scale * w_row_scale) / out_scale)
    out_i8 = matmul_q(W_i8, x_i8, mult, shift)
    return out_i8.astype(np.float64) * out_scale


def compute_llama3_inv_freq(head_dim: int = HEAD_DIM, theta: float = ROPE_THETA,
                             factor: float = ROPE_FACTOR, low_freq_factor: float = ROPE_LOW_FREQ_FACTOR,
                             high_freq_factor: float = ROPE_HIGH_FREQ_FACTOR,
                             orig_max_pos: int = ROPE_ORIG_MAX_POS) -> np.ndarray:
    """Llama-3's RoPE frequency scaling. Transcribed directly from
    transformers.modeling_rope_utils._compute_llama3_parameters (read from
    the installed package source -- pip-installed this session just to
    check this formula, since getting it subtly wrong wouldn't be
    self-evident: there's no reference buffer in the checkpoint's
    safetensors to catch a transcription error against, unlike every other
    weight in this model). (head_dim/2,) float64."""
    dim = head_dim
    inv_freq = 1.0 / (theta ** (np.arange(0, dim, 2, dtype=np.float64) / dim))

    low_freq_wavelen = orig_max_pos / low_freq_factor
    high_freq_wavelen = orig_max_pos / high_freq_factor
    wavelen = 2 * np.pi / inv_freq

    inv_freq_llama = np.where(wavelen > low_freq_wavelen, inv_freq / factor, inv_freq)
    smooth_factor = (orig_max_pos / wavelen - low_freq_factor) / (high_freq_factor - low_freq_factor)
    smoothed_inv_freq = (1 - smooth_factor) * inv_freq_llama / factor + smooth_factor * inv_freq_llama
    is_medium_freq = ~(wavelen < high_freq_wavelen) & ~(wavelen > low_freq_wavelen)
    return np.where(is_medium_freq, smoothed_inv_freq, inv_freq_llama)


def rope_cos_sin(positions: np.ndarray, inv_freq: np.ndarray):
    """positions: (seq_len,). Returns cos, sin, each (seq_len, head_dim)."""
    freqs = np.outer(positions.astype(np.float64), inv_freq)  # (seq_len, head_dim/2)
    emb = np.concatenate([freqs, freqs], axis=-1)              # (seq_len, head_dim)
    return np.cos(emb), np.sin(emb)


def _rotate_half(x: np.ndarray) -> np.ndarray:
    """Matches transformers' rotate_half exactly: splits the head_dim into
    FIRST/SECOND HALF (not interleaved even/odd pairs -- a common mistake,
    double-checked against the real source)."""
    d = x.shape[-1] // 2
    return np.concatenate([-x[..., d:], x[..., :d]], axis=-1)


def apply_rope(x: np.ndarray, cos: np.ndarray, sin: np.ndarray) -> np.ndarray:
    """x: (seq_len, head_dim) for one head. cos/sin: (seq_len, head_dim),
    from rope_cos_sin(). Equivalent to rotating each (x[i], x[i+head_dim/2])
    pair by angle inv_freq[i]*position -- an orthogonal transform, so
    ||apply_rope(x)|| == ||x|| per position (checked in validation)."""
    return x * cos + _rotate_half(x) * sin


def per_head_scale(exact: np.ndarray, n_heads: int, axis_seq: int = 0) -> np.ndarray:
    """Oracle per-head output scale from a float reference, shape
    (seq_len, n_heads*head_dim) or (seq_len, n_heads, head_dim) ->
    (n_heads*head_dim,), one scale repeated across each head's rows.
    NOT a per-tensor scale -- per-tensor crushes heads with smaller
    activation range (measured on real data: one KV head's K used only
    37.6% of the global max, another's V only 38.4% -- same
    per-tensor-vs-per-channel issue already found and fixed once this
    session for ViT-Tiny's Q/K/V; see docs/llama/overview.md)."""
    exact = exact.reshape(exact.shape[0], n_heads, HEAD_DIM)
    head_max = np.max(np.abs(exact), axis=(0, 2))
    return np.repeat(head_max, HEAD_DIM) / 127.0


def gqa_causal_attention_hw(Q_hw: np.ndarray, K_hw: np.ndarray, V_hw: np.ndarray) -> np.ndarray:
    """Hardware-faithful GQA causal attention (flash_attn_query, one call
    per query head per position). Q_hw/K_hw/V_hw already RoPE'd (Q/K) and
    in real units, shape (seq_len, n_heads, head_dim) -- quantized here
    with a PER-HEAD scale (RoPE preserves each head's own norm, so this
    scale carries over from before rotation unchanged). Scores use the
    nats-domain calibration (1 int8 code == 1 real nat) already validated
    for ViT-Tiny's attention -- an arbitrary percentile-range guess
    collapses the softmax to near-one-hot (measured: a score delta of
    only 14 already sends exp(-14) to ~1e-6 of the max).

    Output scale is ANALYTIC, not oracle/calibrated -- same reasoning as
    ViT-Tiny's _derive_attn_scales (calibrate_vit_tiny.py): flash_attn_query's
    own normalization already produces acc = round(weighted_avg(V_i8)*127)
    in [-127*127, 127*127] by construction, independent of the data, so
    requantizing with a FIXED target (127*127 -> 127) makes attn's int8
    output == round(weighted_avg(V_i8)) with no extra precision loss, and
    the real value is recovered with V's OWN scale (v_scale_h), not a
    separate oracle. Verified this matches the oracle-scale version to
    4 decimal places on real data (corr 0.99928 vs 0.99931) -- removes one
    more oracle/calibration dependency entirely, for free.

    Returns (seq_len, n_heads, head_dim) float64."""
    seq_len, n_heads, _ = Q_hw.shape
    n_kv_heads = K_hw.shape[1]
    group = n_heads // n_kv_heads
    shift = 20
    ANALYTIC_ATTN_MULT = int(round((1 << shift) / 127.0))  # acc=127*127 -> out=127, for every head

    def head_scale(hw):
        return np.max(np.abs(hw), axis=(0, 2), keepdims=True) / 127.0  # (1, heads, 1)

    q_scale_h, k_scale_h, v_scale_h = head_scale(Q_hw), head_scale(K_hw), head_scale(V_hw)
    q_i8 = np.clip(np.round(Q_hw / q_scale_h), -128, 127).astype(np.int8)
    k_i8 = np.clip(np.round(K_hw / k_scale_h), -128, 127).astype(np.int8)
    v_i8 = np.clip(np.round(V_hw / v_scale_h), -128, 127).astype(np.int8)

    out = np.zeros((seq_len, n_heads, HEAD_DIM), dtype=np.float64)
    for h in range(n_heads):
        kvh = h // group
        score_mult = int(round(q_scale_h[0, h, 0] * k_scale_h[0, kvh, 0] / math.sqrt(HEAD_DIM) * (1 << shift)))
        cfg = FlashAttnCfg(seq_len=seq_len, head_dim=HEAD_DIM, causal=True,
                            score_mult=score_mult, score_shift=shift,
                            attn_mult=ANALYTIC_ATTN_MULT, attn_shift=shift)
        for s in range(seq_len):
            out_i8 = flash_attn_query(q_i8[s, h], k_i8[:, kvh], v_i8[:, kvh].T, cfg, query_pos=s)
            out[s, h] = out_i8.astype(np.float64) * v_scale_h[0, kvh, 0]
    return out


def swiglu_ffn_hw(x_norm: np.ndarray, W_gate: np.ndarray, W_up: np.ndarray, W_down: np.ndarray,
                   up_out_scale: float, down_out_scale: float,
                   down_smooth_scale: np.ndarray = None, exact_silu: bool = False) -> np.ndarray:
    """Hardware-faithful SwiGLU FFN for one token: gate-proj -> silu (via
    the real RTL-verified swiglu_hw_bestfit) -> *up -> down-proj.

    gate-proj uses SWIGLU_Q44_SCALE (fixed, not a free choice -- see its
    comment); up-proj uses a free scale, recovered correctly in the final
    dequantization (derivation: swiglu_hw_bestfit's output y_i8 satisfies
    y_i8 ~= silu(gate_real)*up_real/up_out_scale, so ffn_h_real =
    y_i8*up_out_scale -- caught an earlier version of this with an
    un-derived extra factor the same way the RMSNorm scale bug was caught:
    checking the per-element ratio against the float reference directly,
    not assuming a formula).

    down_smooth_scale: if given, a SmoothQuant per-channel factor
    (intermediate_size,) for down_proj's input (docs/llama/overview.md)
    -- W_down passed in must already be pre-multiplied by this same factor
    by the caller (calibrate_llama.py's s_down), so this only needs to
    divide ffn_h_hw to complete the exact x'=x/s, W'=W*s identity. None
    (default) preserves the original, un-smoothed behavior exactly.

    exact_silu: diagnostic ablation (docs/llama/overview.md follow-up)
    -- if True, compute the SiLU*up composition in true float
    (silu(gate_hw)*up_hw) instead of swiglu_hw_bestfit()'s int8
    approximation. gate_hw/up_hw are unchanged either way (still
    linear_hw()'s real int8 matmul+requant output), so this isolates
    SwiGLU's OWN nonlinear-approximation error from the surrounding
    linear projections' quantization noise. Default False preserves the
    original hardware-faithful behavior exactly.

    Returns (hidden_size,) float64 -- the FFN's own output, NOT yet added
    to the residual stream (caller does `x = x + swiglu_ffn_hw(...)`, same
    float-residual convention as every other op in this pipeline)."""
    gate_hw = linear_hw(x_norm, W_gate, SWIGLU_Q44_SCALE)
    up_hw = linear_hw(x_norm, W_up, up_out_scale)

    if exact_silu:
        ffn_h_hw = (gate_hw / (1.0 + np.exp(-gate_hw))) * up_hw
    else:
        gate_i8 = np.clip(np.round(gate_hw / SWIGLU_Q44_SCALE), -128, 127).astype(np.int8)
        up_i8 = np.clip(np.round(up_hw / up_out_scale), -128, 127).astype(np.int8)
        ffn_h_i8 = swiglu_hw_bestfit(gate_i8, up_i8)
        ffn_h_hw = ffn_h_i8.astype(np.float64) * up_out_scale
    if down_smooth_scale is not None:
        ffn_h_hw = ffn_h_hw / down_smooth_scale

    return linear_hw(ffn_h_hw, W_down, down_out_scale)


def _fit_ln_segments(n_segments: int):
    """Best-fit line per segment for ln(1+f), f in [0,1) (continuous fit; not yet
    bit-width-constrained -- feasibility study, see docs/llama/overview.md)."""
    edges = np.linspace(0.0, 1.0, n_segments + 1)
    return [np.polyfit(g, np.log1p(g), 1)
            for g in (np.linspace(edges[i], edges[i + 1], 2000, endpoint=False) for i in range(n_segments))]


_LN_PW2_COEFS = _fit_ln_segments(2)


def ln_eval_pw2(xq: int, bits: int, out_bits: int) -> int:
    """ln_eval with the mantissa's log2(1+f)~=f line replaced by a 2-segment
    best fit (breakpoint at f=0.5). Same octave/exponent handling as ln_eval."""
    if xq <= 0:
        return 0
    msb = xq.bit_length() - 1
    aq = msb - bits
    width = xq.bit_length()
    if width - 1 - bits < 0:
        k1 = xq << (bits + 1 - width)
    else:
        k1 = (xq >> (width - 1 - bits)) & ((1 << (bits + 1)) - 1)
    f = k1 / float(1 << bits) - 1.0
    slope, intercept = _LN_PW2_COEFS[min(int(f * 2), 1)]
    yq = round((aq * math.log(2) + slope * f + intercept) * (1 << bits))
    lo, hi = -(1 << (out_bits - 1)), (1 << (out_bits - 1)) - 1
    return max(lo, min(hi, yq))


_SIGMA_TABLES = {}


def _silu_sigma_table(frac_w: int, ln_fn, gate_shift: int = 0) -> np.ndarray:
    """sigma(x) in Q0.frac_w for every int8 gate code x (-128..127), via the
    hardware chain alpha(flat) -> exp -> +1 -> ln -> negate -> exp. The chain
    depends only on x, so a 256-entry table is bit-identical to evaluating it
    per element (a software shortcut; the hardware evaluates per lane)."""
    key = (frac_w, ln_fn.__name__, gate_shift)
    if key not in _SIGMA_TABLES:
        aq = max(frac_w, 8)
        anch = _vpu.exp_anchor_table(8, aq)
        tab = np.zeros(256, dtype=np.int64)
        for x in range(-128, 128):
            # gate code x is at scale 2^gate_shift/16 -> effective Q4.4 code x<<gate_shift (the
            # alpha stage saturates at +-8.0 real, where sigma is already 0/1 to table precision)
            a = _vpu.alpha_stabilizer_eval(x << gate_shift, 4, frac_w, 4, [(999.0, 1.0)])
            e = _vpu.exp_eval(a, frac_w, anch, aq, None)
            lv = ln_fn(e + (1 << frac_w), frac_w, 4 + frac_w)
            nl = max(-(1 << (3 + frac_w)), min((1 << (3 + frac_w)) - 1, -lv))
            rc = _vpu.exp_eval(nl, frac_w, anch, aq, None)
            tab[x + 128] = ((1 << frac_w) - rc) if x < 0 else rc
        _SIGMA_TABLES[key] = tab
    return _SIGMA_TABLES[key]


def swiglu_hw_v2(gate_i8: np.ndarray, up_i8: np.ndarray, frac_w: int = 6, ln_fn=None,
                  dynamic_gain: bool = True, gate_shift: int = 0):
    """SwiGLU with the fixes found by the SiLU study (docs/llama/overview.md):
    sigmoid chain run at frac_w=6 (was 4), 2-segment ln, the gate-multiply kept
    wide (no early int8 quantization of silu(x)), and ONE requantization at the
    end with a per-token output gain 2^e (real = y_i8 * up_scale / 2^e), chosen
    so max|y| just fits int8 -- same idea as RMSNorm v2's dynamic output shift.
    gate_i8/up_i8: (..., N) int8; the gain is per row (last axis).
    gate_shift: the gate codes are at scale 2^gate_shift/16 (default 1/16, Q4.4,
    range +-7.94). Real gate-proj outputs reach +-23 in layers 0,1,13,14,15
    (massive activations: 0.002% of elements carry 87% of the SwiGLU output
    energy), so those layers need gate_shift 1-2 (range +-15.9 / +-31.75), set
    statically per layer by firmware. The alpha stage multiplies the code by
    2^gate_shift; the output gain absorbs the same factor.
    Returns (y_i8 (..., N) int8, e (..., 1) int64)."""
    ln_fn = ln_fn or ln_eval_pw2
    x = np.asarray(gate_i8, dtype=np.int64)
    g = np.asarray(up_i8, dtype=np.int64)
    sig = _silu_sigma_table(frac_w, ln_fn, gate_shift)[x + 128]
    prod = (x << gate_shift) * sig * g                                   # silu(x)*g * 2^(frac_w+4), exact
    total = frac_w + 4
    if dynamic_gain:
        mx = np.maximum(np.max(np.abs(prod), axis=-1, keepdims=True), 1)
        e = np.floor(np.log2(127.0 * (1 << total) / mx)).astype(np.int64)
        e = np.clip(e, -8, 12)
    else:
        e = np.zeros(prod.shape[:-1] + (1,), dtype=np.int64)
    sh = total - e                                       # right shift (>=1 in practice)
    y = (prod + (1 << (sh - 1))) >> sh
    return np.clip(y, -128, 127).astype(np.int8), e


def load_layer_weights(layer_idx: int, ckpt_dir: str = CKPT_FP16) -> dict:
    """One transformer layer's weights, float32, from the fp16 checkpoint."""
    prefix = f"model.layers.{layer_idx}."
    with safe_open(os.path.join(ckpt_dir, "model.safetensors"), framework="pt") as f:
        def get(name):
            return f.get_tensor(prefix + name).to(torch.float32).numpy()
        return {
            "ln1": get("input_layernorm.weight"),
            "ln2": get("post_attention_layernorm.weight"),
            "Wq": get("self_attn.q_proj.weight"),
            "Wk": get("self_attn.k_proj.weight"),
            "Wv": get("self_attn.v_proj.weight"),
            "Wo": get("self_attn.o_proj.weight"),
            "Wgate": get("mlp.gate_proj.weight"),
            "Wup": get("mlp.up_proj.weight"),
            "Wdown": get("mlp.down_proj.weight"),
        }


def causal_attention_exact(Q: np.ndarray, K: np.ndarray, V: np.ndarray) -> np.ndarray:
    """Exact float GQA causal attention. Q:(seq,n_heads,head_dim),
    K,V:(seq,n_kv_heads,head_dim) already RoPE'd (Q/K). Used ONLY to derive
    local oracle calibration scales (see transformer_block_hw) -- not part
    of the hardware-faithful path itself."""
    seq_len, n_heads, head_dim = Q.shape
    n_kv_heads = K.shape[1]
    group = n_heads // n_kv_heads
    scale = 1.0 / math.sqrt(head_dim)
    out = np.zeros_like(Q)
    for h in range(n_heads):
        kvh = h // group
        for s in range(seq_len):
            sc = (Q[s, h] @ K[:s + 1, kvh].T) * scale
            sc -= sc.max()
            wgt = np.exp(sc)
            wgt /= wgt.sum()
            out[s, h] = wgt @ V[:s + 1, kvh]
    return out


def transformer_block_hw(x_hw: np.ndarray, ids: list, w: dict) -> np.ndarray:
    """One full transformer block (attention + SwiGLU FFN), hardware-faithful,
    chainable over all N_LAYERS layers. x_hw: (seq_len, hidden_size) float64
    residual stream (the previous block's hw output, or the embedding for
    layer 0). ids: token ids (for rmsnorm_pipeline's BOS dispatch). w: this
    layer's weights (load_layer_weights()).

    Calibration note: every out_scale here is an ORACLE scale (pre-
    calibration, per docs/llama/overview.md Step 5), but derived
    LOCALLY -- from the exact float computation applied to x_hw itself
    (this block's actual hw input), not from a separate all-exact reference
    model. This is the same convention validated in Step 6's single-block
    script: it isolates "does the hw composition correctly approximate
    float math for THIS block's actual input" from "is calibration good",
    and keeps working when chained across layers where x_hw has already
    accumulated upstream hw error (an all-exact reference would derive
    scales for a distribution the hw pipeline never actually produces).

    Returns (seq_len, hidden_size) float64, the updated residual stream."""
    seq_len = x_hw.shape[0]
    inv_freq = compute_llama3_inv_freq()
    cos, sin = rope_cos_sin(np.arange(seq_len), inv_freq)

    x_norm1_hw = np.stack([rmsnorm_pipeline(x_hw[i], w["ln1"], ids[i]) for i in range(seq_len)])
    x_norm1_exact = np.stack([rmsnorm_exact(x_hw[i], w["ln1"]) for i in range(seq_len)])

    q_exact = (x_norm1_exact @ w["Wq"].T).reshape(seq_len, N_HEADS, HEAD_DIM)
    k_exact = (x_norm1_exact @ w["Wk"].T).reshape(seq_len, N_KV_HEADS, HEAD_DIM)
    v_exact = (x_norm1_exact @ w["Wv"].T).reshape(seq_len, N_KV_HEADS, HEAD_DIM)

    q_out_scale = per_head_scale(q_exact.reshape(seq_len, -1), N_HEADS)
    k_out_scale = per_head_scale(k_exact.reshape(seq_len, -1), N_KV_HEADS)
    v_out_scale = per_head_scale(v_exact.reshape(seq_len, -1), N_KV_HEADS)

    q_hw = np.stack([linear_hw(x_norm1_hw[s], w["Wq"], q_out_scale)
                      for s in range(seq_len)]).reshape(seq_len, N_HEADS, HEAD_DIM)
    k_hw = np.stack([linear_hw(x_norm1_hw[s], w["Wk"], k_out_scale)
                      for s in range(seq_len)]).reshape(seq_len, N_KV_HEADS, HEAD_DIM)
    v_hw = np.stack([linear_hw(x_norm1_hw[s], w["Wv"], v_out_scale)
                      for s in range(seq_len)]).reshape(seq_len, N_KV_HEADS, HEAD_DIM)
    q_hw_r = np.stack([apply_rope(q_hw[s], cos[s], sin[s]) for s in range(seq_len)])
    k_hw_r = np.stack([apply_rope(k_hw[s], cos[s], sin[s]) for s in range(seq_len)])

    q_exact_r = np.stack([apply_rope(q_exact[s], cos[s], sin[s]) for s in range(seq_len)])
    k_exact_r = np.stack([apply_rope(k_exact[s], cos[s], sin[s]) for s in range(seq_len)])
    attn_exact = causal_attention_exact(q_exact_r, k_exact_r, v_exact)

    attn_hw = gqa_causal_attention_hw(q_hw_r, k_hw_r, v_hw)  # output scale is now analytic, not oracle
    attn_hw_flat = attn_hw.reshape(seq_len, -1)

    o_exact = attn_exact.reshape(seq_len, -1) @ w["Wo"].T
    o_out_scale = np.max(np.abs(o_exact)) / 127.0
    o_hw = np.stack([linear_hw(attn_hw_flat[s], w["Wo"], o_out_scale) for s in range(seq_len)])
    x1_hw = x_hw + o_hw

    x_norm2_hw = np.stack([rmsnorm_pipeline(x1_hw[i], w["ln2"], ids[i]) for i in range(seq_len)])
    x_norm2_exact = np.stack([rmsnorm_exact(x1_hw[i], w["ln2"]) for i in range(seq_len)])
    up_exact = x_norm2_exact @ w["Wup"].T
    gate_exact = x_norm2_exact @ w["Wgate"].T
    ffn_h_exact = (gate_exact / (1.0 + np.exp(-gate_exact))) * up_exact
    ffn_out_exact = ffn_h_exact @ w["Wdown"].T

    up_out_scale = np.max(np.abs(up_exact)) / 127.0
    down_out_scale = np.max(np.abs(ffn_out_exact)) / 127.0

    ffn_out_hw = np.stack([swiglu_ffn_hw(x_norm2_hw[s], w["Wgate"], w["Wup"], w["Wdown"],
                                          up_out_scale, down_out_scale) for s in range(seq_len)])
    return x1_hw + ffn_out_hw


def transformer_block_hw_calibrated(x_hw: np.ndarray, ids: list, w: dict, calib: dict,
                                     exact_rmsnorm: bool = False, exact_silu: bool = False) -> np.ndarray:
    """Same block as transformer_block_hw, but using FIXED, precomputed
    calibration scales (calib, from tools/scripts/llama32_1b/calibrate_llama.py
    -- docs/llama/overview.md Step 5) instead of a local oracle re-derived
    from the exact float reference every call. This is the realistic/
    deployable path: no ground truth is needed at inference time, only at
    calibration time (same split ViT-Tiny's calibrate_vit_tiny.py makes
    between calibration-time hooks and forward_int8()'s deployed path).

    calib: dict with keys 'q_scale' (N_HEADS*HEAD_DIM,), 'k_scale'/'v_scale'
    (N_KV_HEADS*HEAD_DIM,), 'o_scale'/'up_scale'/'down_scale' (scalar), plus
    the SmoothQuant factors 's1'/'s2' (HIDDEN_SIZE,) and 's_o' (HIDDEN_SIZE,)/
    's_down' (INTERMEDIATE_SIZE,) -- see calibrate_llama.py for how all of
    these are derived (percentile-based over a calibration prompt set, not
    a single oracle input).

    SmoothQuant (docs/llama/overview.md's depth-collapse finding):
    linear_hw()'s activation input is quantized with one PER-TENSOR dynamic
    scale, so a few large, consistent channels crush everything else's
    precision -- exactly what calibration alone (q/k/v/o/up/down_scale,
    which only fix the OUTPUT scale) cannot touch. s1/s2 are folded
    straight into ln1/ln2's gamma (x'=x/s, W'=W*s is an exact identity
    before quantization, so RMSNorm's own scale-invariant normalize step is
    untouched -- only the final gamma multiply changes); s_o/s_down have no
    norm to fold into, so they're applied as explicit divides on
    attn_hw_flat / ffn_h_hw instead, with Wo/Wdown pre-multiplied to match.

    exact_rmsnorm / exact_silu: diagnostic ablation toggles (both default
    False, preserving the existing hardware-faithful behavior exactly) --
    docs/llama/overview.md's follow-up: neither local-oracle nor real
    (SmoothQuant+percentile) calibration fixed the depth-collapse, which
    points at plain round-to-nearest rounding, not scale choice. Before
    committing to a bigger fix (GPTQ-style compensation), pinpoint WHICH
    op's rounding actually matters by swapping one nonlinear primitive at
    a time for its exact-math equivalent, everything else unchanged:
      exact_rmsnorm=True: both RMSNorms use rmsnorm_exact() (as already
        done unconditionally for EXACT_TOKEN_IDS, see rmsnorm_pipeline)
        instead of rmsnorm_hw_wide()'s ln/exp Q4.4 approximation, for
        EVERY token, not just BOS.
      exact_silu=True: the SiLU*up composition uses true float
        silu(gate_hw)*up_hw instead of swiglu_hw_bestfit()'s int8
        (flat-alpha sigmoid + wide-ln + saturating cast) approximation --
        gate_hw/up_hw themselves are unchanged (still the real int8
        matmul+requant outputs of linear_hw(), so this isolates SwiGLU's
        OWN nonlinear-approximation error from the surrounding linear
        projections' quantization noise, not from the matmuls themselves).
    Both still re-quantize their output to int8 for the next op exactly as
    before -- this changes ONLY how the nonlinear step itself is computed,
    not the hardware-faithful quantization boundary around it.

    Returns (seq_len, hidden_size) float64, the updated residual stream."""
    seq_len = x_hw.shape[0]
    inv_freq = compute_llama3_inv_freq()
    cos, sin = rope_cos_sin(np.arange(seq_len), inv_freq)

    ln1_s = w["ln1"] / calib["s1"]
    Wq_s = w["Wq"] * calib["s1"][None, :]
    Wk_s = w["Wk"] * calib["s1"][None, :]
    Wv_s = w["Wv"] * calib["s1"][None, :]
    ln2_s = w["ln2"] / calib["s2"]
    Wgate_s = w["Wgate"] * calib["s2"][None, :]
    Wup_s = w["Wup"] * calib["s2"][None, :]
    Wo_s = w["Wo"] * calib["s_o"][None, :]
    Wdown_s = w["Wdown"] * calib["s_down"][None, :]

    rmsnorm_fn = (lambda xi, wi, ti: rmsnorm_exact(xi, wi)) if exact_rmsnorm else rmsnorm_pipeline
    x_norm1_hw = np.stack([rmsnorm_fn(x_hw[i], ln1_s, ids[i]) for i in range(seq_len)])

    q_hw = np.stack([linear_hw(x_norm1_hw[s], Wq_s, calib["q_scale"])
                      for s in range(seq_len)]).reshape(seq_len, N_HEADS, HEAD_DIM)
    k_hw = np.stack([linear_hw(x_norm1_hw[s], Wk_s, calib["k_scale"])
                      for s in range(seq_len)]).reshape(seq_len, N_KV_HEADS, HEAD_DIM)
    v_hw = np.stack([linear_hw(x_norm1_hw[s], Wv_s, calib["v_scale"])
                      for s in range(seq_len)]).reshape(seq_len, N_KV_HEADS, HEAD_DIM)
    q_hw_r = np.stack([apply_rope(q_hw[s], cos[s], sin[s]) for s in range(seq_len)])
    k_hw_r = np.stack([apply_rope(k_hw[s], cos[s], sin[s]) for s in range(seq_len)])

    attn_hw = gqa_causal_attention_hw(q_hw_r, k_hw_r, v_hw)
    attn_hw_smooth = attn_hw.reshape(seq_len, -1) / calib["s_o"]

    o_hw = np.stack([linear_hw(attn_hw_smooth[s], Wo_s, calib["o_scale"]) for s in range(seq_len)])
    x1_hw = x_hw + o_hw

    x_norm2_hw = np.stack([rmsnorm_fn(x1_hw[i], ln2_s, ids[i]) for i in range(seq_len)])
    ffn_out_hw = np.stack([swiglu_ffn_hw(x_norm2_hw[s], Wgate_s, Wup_s, Wdown_s,
                                          calib["up_scale"], calib["down_scale"],
                                          down_smooth_scale=calib["s_down"],
                                          exact_silu=exact_silu) for s in range(seq_len)])
    return x1_hw + ffn_out_hw


def lm_head_hw(x_final_hw: np.ndarray, final_norm_weight: np.ndarray, embed_table: np.ndarray,
               token_id: int, out_scale: float = None) -> np.ndarray:
    """Final RMSNorm + LM head (tied to the embedding table, transposed) for
    ONE token's final hidden state. Returns (vocab_size,) float64 logits
    (relative order only matters for argmax -- the OUTPUT requantization
    uses one scalar oracle scale here, not a per-row array: unlike Q/K/V's
    physically-grouped heads, vocab rows have no such grouping to justify
    per-row output scaling, and matmul_q's per-row path is a Python loop
    over quant() that would be needlessly slow at 128256 rows for no
    accuracy benefit here. Weight quantization inside linear_hw is still
    per-row as always -- this only concerns the output scale).

    out_scale: if given, a FIXED calibrated scale (calibrate_llama.py) --
    the realistic/deployable path. If None (default), falls back to a
    local oracle derived from this call's own exact float logits (kept for
    the diagnostic oracle comparison already reported, see
    docs/llama/overview.md Step 2's chaining finding)."""
    x_norm = rmsnorm_pipeline(x_final_hw, final_norm_weight, token_id)
    if out_scale is None:
        logits_exact = x_norm @ embed_table.T
        out_scale = np.max(np.abs(logits_exact)) / 127.0
    return linear_hw(x_norm, embed_table, out_scale)


def load_w8a8_layer_weights(layer_idx: int, ckpt_dir: str = CKPT_W8A8) -> dict:
    """One transformer layer's weights from the production W8A8 checkpoint
    (RedHatAI/Llama-3.2-1B-Instruct-quantized.w8a8, SmoothQuant+GPTQ,
    published 98.7% accuracy recovery vs. fp16 -- docs/llama/overview.md
    §1) -- already-quantized per-channel int8 weights + their own scales,
    used AS-IS (no re-derivation, no calibration pass of our own needed).
    Confirmed via direct inspection of the safetensors (not assumed):
    weight is plain int8 (out,in), weight_scale is (out,1) bf16, one scale
    per OUTPUT channel -- exactly matching quantize_weight_per_row()'s own
    convention elsewhere in this file, just computed by someone else's
    validated SmoothQuant+GPTQ pipeline instead of ours."""
    prefix = f"model.layers.{layer_idx}."
    with safe_open(os.path.join(ckpt_dir, "model.safetensors"), framework="pt") as f:
        def get_f32(name):
            return f.get_tensor(prefix + name).to(torch.float32).numpy()

        def get_i8(name):
            return f.get_tensor(prefix + name).numpy()

        def get_wscale(name):
            return f.get_tensor(prefix + name).to(torch.float32).numpy().reshape(-1)

        return {
            "ln1": get_f32("input_layernorm.weight"),
            "ln2": get_f32("post_attention_layernorm.weight"),
            "Wq_i8": get_i8("self_attn.q_proj.weight"), "Wq_scale": get_wscale("self_attn.q_proj.weight_scale"),
            "Wk_i8": get_i8("self_attn.k_proj.weight"), "Wk_scale": get_wscale("self_attn.k_proj.weight_scale"),
            "Wv_i8": get_i8("self_attn.v_proj.weight"), "Wv_scale": get_wscale("self_attn.v_proj.weight_scale"),
            "Wo_i8": get_i8("self_attn.o_proj.weight"), "Wo_scale": get_wscale("self_attn.o_proj.weight_scale"),
            "Wgate_i8": get_i8("mlp.gate_proj.weight"), "Wgate_scale": get_wscale("mlp.gate_proj.weight_scale"),
            "Wup_i8": get_i8("mlp.up_proj.weight"), "Wup_scale": get_wscale("mlp.up_proj.weight_scale"),
            "Wdown_i8": get_i8("mlp.down_proj.weight"), "Wdown_scale": get_wscale("mlp.down_proj.weight_scale"),
        }


def linear_w8a8_hw(x_real: np.ndarray, W_i8: np.ndarray, w_row_scale: np.ndarray,
                    x_scale: float = None) -> np.ndarray:
    """Hardware-faithful int8 matmul using ALREADY per-channel-quantized
    weights (from a production W8A8 checkpoint) instead of re-deriving our
    own weight scale, with dynamic per-token activation quantization --
    matches that checkpoint's own 'token'/dynamic activation strategy
    exactly (confirmed via config.json's quantization_config), which also
    happens to match linear_hw()'s own default x_scale=None behavior.

    Unlike linear_hw(), this does NOT requantize the output back to int8 --
    it dequantizes the int32 accumulator straight to float
    (acc * x_scale * w_row_scale), the same way a real W8A8 deployment
    keeps activations in float/bf16 between Linear layers (no int8
    restaging of the OUTPUT -- that's specific to OUR hardware's
    int8-chained SRAM datapath between fixed-function ops, not part of how
    a GPU/CPU int8 kernel is built). docs/llama/overview.md's
    follow-up: this isolates "how much does swapping in OUR hardware's own
    nonlinear approximations cost" from "did we calibrate the linear ops
    correctly" -- the latter is now simply inherited from a
    professionally-calibrated checkpoint instead of re-derived from
    scratch, removing our own calibration as a confound entirely.

    x_real: (in_features,) float. W_i8: (out_features, in_features) int8.
    w_row_scale: (out_features,) float, per-output-channel.
    Returns (out_features,) float64."""
    x_scale = x_scale if x_scale is not None else np.max(np.abs(x_real)) / 127.0
    x_i8 = np.clip(np.round(x_real / x_scale), -128, 127).astype(np.int8)
    acc = np.asarray(W_i8, np.int64) @ np.asarray(x_i8, np.int64)
    return acc.astype(np.float64) * x_scale * w_row_scale


def transformer_block_w8a8_hw(x_hw: np.ndarray, ids: list, w: dict,
                               exact_rmsnorm: bool = False, exact_silu: bool = False,
                               swiglu_fn=None, rmsnorm_impl=None, gate_shift: int = 0, attn_fn=None,
                               capture: dict = None) -> np.ndarray:
    """One full transformer block using a production W8A8 checkpoint's own
    (SmoothQuant+GPTQ-calibrated) int8 Linear weights as-is
    (load_w8a8_layer_weights() + linear_w8a8_hw()), with OUR hardware's
    nonlinear primitives (RMSNorm, SiLU) swapped in by default --
    docs/llama/overview.md's follow-up, directly answering "how much
    does our hardware specifically cost, given an otherwise-accurate
    backbone" with our own calibration/SmoothQuant work removed from the
    picture entirely (§5's version of this question still had our own
    from-scratch calibration as a possible confound; this one doesn't).

    Attention is NOT quantized here -- the checkpoint's own recipe only
    targets 'Linear' layers (confirmed directly: config.json's
    quantization_config -> targets: ["Linear"]), so attention runs in
    exact float (causal_attention_exact), matching what the real deployed
    W8A8 model actually does -- this function isolates RMSNorm/SiLU's own
    cost, not attention's (a separate, later question).

    exact_rmsnorm / exact_silu: True reproduces the checkpoint's OWN exact
    nonlinear math (the "what would the real W8A8 model itself predict"
    baseline); False (default) swaps in our hardware model instead -- run
    both and diff them to isolate our hardware's own cost cleanly.
    exact_silu=False still needs to quantize gate (to the hardware's FIXED
    SWIGLU_Q44_SCALE domain -- unavoidable, not a free choice, see its
    comment) and up (a free scale -- dynamic per-token, same convention as
    every activation quantization in this function) to feed
    swiglu_hw_bestfit's own int8 inputs. swiglu_fn: if given, called as
    swiglu_fn(gate_i8, up_i8) -> int8 instead of the default
    swiglu_hw_bestfit -- lets a candidate fix (e.g. docs/llama/overview.md
    §5's ln_eval/output-precision fixes) be dropped in without touching
    this function's own control flow. Ignored when exact_silu=True.

    Returns (seq_len, hidden_size) float64, the updated residual stream."""
    seq_len = x_hw.shape[0]
    inv_freq = compute_llama3_inv_freq()
    cos, sin = rope_cos_sin(np.arange(seq_len), inv_freq)
    rmsnorm_fn = (lambda xi, wi, ti: rmsnorm_exact(xi, wi)) if exact_rmsnorm else (
        rmsnorm_impl if rmsnorm_impl is not None else rmsnorm_pipeline)

    x_norm1 = np.stack([rmsnorm_fn(x_hw[i], w["ln1"], ids[i]) for i in range(seq_len)])
    q = np.stack([linear_w8a8_hw(x_norm1[s], w["Wq_i8"], w["Wq_scale"])
                  for s in range(seq_len)]).reshape(seq_len, N_HEADS, HEAD_DIM)
    k = np.stack([linear_w8a8_hw(x_norm1[s], w["Wk_i8"], w["Wk_scale"])
                  for s in range(seq_len)]).reshape(seq_len, N_KV_HEADS, HEAD_DIM)
    v = np.stack([linear_w8a8_hw(x_norm1[s], w["Wv_i8"], w["Wv_scale"])
                  for s in range(seq_len)]).reshape(seq_len, N_KV_HEADS, HEAD_DIM)
    q_r = np.stack([apply_rope(q[s], cos[s], sin[s]) for s in range(seq_len)])
    k_r = np.stack([apply_rope(k[s], cos[s], sin[s]) for s in range(seq_len)])

    attn = (attn_fn if attn_fn is not None else causal_attention_exact)(q_r, k_r, v)
    attn_flat = attn.reshape(seq_len, -1)
    o = np.stack([linear_w8a8_hw(attn_flat[s], w["Wo_i8"], w["Wo_scale"]) for s in range(seq_len)])
    x1 = x_hw + o

    x_norm2 = np.stack([rmsnorm_fn(x1[i], w["ln2"], ids[i]) for i in range(seq_len)])
    gate = np.stack([linear_w8a8_hw(x_norm2[s], w["Wgate_i8"], w["Wgate_scale"]) for s in range(seq_len)])
    up = np.stack([linear_w8a8_hw(x_norm2[s], w["Wup_i8"], w["Wup_scale"]) for s in range(seq_len)])
    if capture is not None:                               # real activations for the offline ablations
        capture.update(x=x_hw.copy(), x1=x1.copy(), gate=gate.copy(), up=up.copy())

    if exact_silu:
        ffn_h = (gate / (1.0 + np.exp(-gate))) * up
    else:
        gate_i8 = np.clip(np.round(gate / (SWIGLU_Q44_SCALE * (1 << gate_shift))), -128, 127).astype(np.int8)
        up_scale = np.max(np.abs(up), axis=1, keepdims=True) / 127.0  # dynamic per-token
        up_i8 = np.clip(np.round(up / up_scale), -128, 127).astype(np.int8)
        fn = swiglu_fn if swiglu_fn is not None else swiglu_hw_bestfit
        res = fn(gate_i8, up_i8)
        if isinstance(res, tuple):                       # (y_i8, e): real = y * up_scale / 2^e
            ffn_h = res[0].astype(np.float64) * up_scale / (2.0 ** res[1])
        else:
            ffn_h = res.astype(np.float64) * up_scale

    ffn_out = np.stack([linear_w8a8_hw(ffn_h[s], w["Wdown_i8"], w["Wdown_scale"]) for s in range(seq_len)])
    return x1 + ffn_out
