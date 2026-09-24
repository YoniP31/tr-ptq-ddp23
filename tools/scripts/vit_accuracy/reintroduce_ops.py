#!/usr/bin/env python3
"""
tools/scripts/vit_accuracy/reintroduce_ops.py — reintroduce the REAL hardware-
matching quantized operators one at a time, on top of the static
per-channel activation quantization foundation validated in
per_channel_probe.py (per-CHANNEL STATIC int8: 42/50 top-1, matching the
82%/84% float ceiling; per-TENSOR: 0/50).

Order matters here. Every linear projection in this model (QKV, O-proj, FFN
gate/down, patch embed) CONTRACTS over the feature/channel axis -- the same
axis the per-channel scale lives on. Real INT8xINT8 MAC arithmetic can only
apply one correction multiplier AFTER accumulation; if each contracted
element carries a different implicit scale, that's not recoverable by a
single post-hoc multiply. Operations that do NOT contract over that axis --
GELU (purely elementwise) and the attention-output value-sum (contracts over
SEQUENCE, not channel; V's per-channel scale factors out of that sum since
it doesn't depend on the summed index) -- have no such conflict and can be
reintroduced as real int8 arithmetic for free. The Q.K score dot product
(contracts over head_dim, the per-channel axis for Q/K) and the linear
projections are expected to be where this tension actually shows up.

Every checkpoint keeps its own pre-calibrated per-channel static scale
(from calibrate_static_scales() below, calibrated once on the exact-float
forward pass, same methodology as per_channel_probe.py) regardless of
whether that stage is computed via the real quantized op or the float
placeholder -- this keeps the swap-in/swap-out uniform and comparable.

Flags (each gates one stage; combine to layer them up):
  --real-gelu   : real gelu_hw() hardware LUT model
  --real-attn   : real int8 dot-product scoring + Q24-LUT online softmax +
                  int8 value-sum, via the real flash_attn_query()
  --real-linear : real INT8xINT8 matmul for QKV/oproj/ffn projections,
                  using a naive single "mean of per-channel scales" post-hoc
                  dequant -- the empirical test of the contraction-axis
                  mixed-scale concern described above.

Usage:
  python3 tools/scripts/vit_accuracy/reintroduce_ops.py --n 5
  python3 tools/scripts/vit_accuracy/reintroduce_ops.py --n 5 --real-gelu
  python3 tools/scripts/vit_accuracy/reintroduce_ops.py --n 5 --real-gelu --real-attn
  python3 tools/scripts/vit_accuracy/reintroduce_ops.py --n 5 --real-gelu --real-attn --real-linear
"""
import argparse, csv, importlib.util, os, sys
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "data"))

from models.vit_tiny import (VitTinyWeights, VIT_TINY_CFG, preprocess, extract_patches,
                             _layernorm_vec, _float_softmax, _float_gelu)
from infra.tr_math_hw import gelu_hw, rmsnorm_hw_batch, rmsnorm_hw_signguard_fixed_batch, softmax_hw_ex
from infra.quant import quant as _quant_arr, softmax_row
from models.flash_attn import FlashAttnCfg, flash_attn_query
from scales import SCALES
from _common import _load_float_weights, load_image  # noqa: E402

W_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny")
IMG_DIR = os.path.join(W_DIR, "accuracy_images")

# gelu_hw()'s fixed hardware-assumed input/output scale (Q4.4, FRAC_W=4 ->
# 1/16). GELU is not scale-covariant, so its input must be presented in this
# specific fixed domain regardless of any per-channel calibrated scale --
# see the real_gelu branch in _block() below.
HW_GELU_SCALE = 1.0 / 16.0


def _load_weight_scales():
    spec = importlib.util.spec_from_file_location("weight_scales", os.path.join(W_DIR, "weight_scales.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m.WEIGHT_SCALES


def _load_int8_weights():
    d = os.path.join(W_DIR, "weights_int8")
    ld = lambda n: np.load(os.path.join(d, f"{n}.npy"))
    return {
        "W_Q": [ld(f"layer_{i}_W_Q") for i in range(12)], "W_K": [ld(f"layer_{i}_W_K") for i in range(12)],
        "W_V": [ld(f"layer_{i}_W_V") for i in range(12)], "W_O": [ld(f"layer_{i}_W_O") for i in range(12)],
        "W_gate": [ld(f"layer_{i}_W_gate") for i in range(12)], "W_down": [ld(f"layer_{i}_W_down") for i in range(12)],
    }


def _quantize_pc(x_f, scale):
    return np.clip(np.round(x_f / scale), -127, 127).astype(np.int8)


def _dequantize_pc(x_i8, scale):
    return x_i8.astype(np.float64) * scale


def make_static_pc_roundtrip(static_scales):
    def rt(x, key):
        scale = static_scales[key]
        return _dequantize_pc(_quantize_pc(x, scale), scale)
    return rt


def make_calibration_roundtrip(stats):
    def rt(x, key):
        m = np.max(np.abs(x), axis=0)
        stats[key] = np.maximum(stats.get(key, m), m)
        return x
    return rt


_RMSNORM_OUT_SCALE = 1.0 / 16.0   # rmsnorm_hw's Q4.4 output convention (same FRAC_W=4 as GELU)
_SOFTMAX_HW_IN_SCALE = 1.0 / 16.0  # softmax_hw's Q4.4 domain (real range +-8), same as gelu_hw


def _streaming_softmax_hw_row(scores_nats_row):
    """
    Real softmax_hw (RTL SM_P1..SM_P4, N=8) composed across tiles via an
    online-softmax-style streaming merge -- the bit-true model of the
    intended design described for this investigation (does not exist in any
    RTL/firmware/test harness today; see hw_function_accuracy.py's
    streaming_softmax_hw() for the full derivation and verification). The
    cross-tile logsumexp merge and final renormalize run in float
    (controller/firmware-side orchestration, not the coarse VPU backbone --
    a flagged modeling choice, see that file's docstring).
    scores_nats_row: (seq_k,) float, already the correctly-scaled real score.
    Returns (seq_k,) float attention weights, summing to 1.
    """
    import math
    x_i8 = np.clip(np.round(scores_nats_row / _SOFTMAX_HW_IN_SCALE), -128, 127).astype(np.int8)
    n = len(x_i8)
    n_tiles = (n + 7) // 8
    tile_outs, zs, valid_lens = [], [], []
    for t in range(n_tiles):
        tile = x_i8[t * 8:(t + 1) * 8]
        vlen = len(tile)
        if vlen < 8:
            tile = np.concatenate([tile, np.full(8 - vlen, -128, dtype=np.int8)])
        out_t, z_t = softmax_hw_ex(tile)
        tile_outs.append(out_t)
        zs.append(z_t)
        valid_lens.append(vlen)
    zs_real = np.array(zs, dtype=np.float64) * _SOFTMAX_HW_IN_SCALE
    z_global = zs_real.max() + math.log(np.sum(np.exp(zs_real - zs_real.max())))
    out = []
    for t in range(n_tiles):
        rescale = math.exp(zs_real[t] - z_global)
        out.append(tile_outs[t][:valid_lens[t]].astype(np.float64) / 255.0 * rescale)
    out = np.concatenate(out)
    return out / out.sum()


USE_FIXED_RMSNORM = False  # module-level toggle for the quick before/after verification


def _rmsnorm_real(x_rows, weight, bias, sumsq_log=None, use_fixed=None):
    """
    Real HW RMSNorm (per-8-group, tr_soc_ctrl_int RM_P1..RM_P4 via rmsnorm_hw_batch)
    in place of _layernorm_vec's mean-subtract + variance-normalize. This is
    the actual deployed-hardware primitive -- currently NOT used by
    forward_int8() at all (see vit_tiny.py's "Per-block norms are computed in
    SOFTWARE (real LayerNorm, not the HW RMSNorm primitive)" and
    docs/known_issues.md: it was already measured to collapse this
    checkpoint's accuracy to 0%, because Σx² per 8-group needs to clear ~3000
    for the hardware's log/exp backbone to stay numerically valid). This
    re-tests that finding on the per-channel foundation, which gives each
    channel much better int8 range utilization than the old per-tensor
    scheme -- worth confirming directly rather than assuming the old result
    still holds.

    x_rows: (seq_len, dim) or (dim,) float. dim must be a multiple of 8.
    sumsq_log: optional list to append each group's Σx² to, for diagnostics.
    """
    was_1d = np.ndim(x_rows) == 1
    x_rows = np.atleast_2d(x_rows)
    seq_len, dim = x_rows.shape
    assert dim % 8 == 0, "RMSNorm HW primitive requires dim a multiple of 8"

    # Fresh per-channel scale, fully utilizing +-127 (RMSNorm's x[k]/rms(x) is
    # scale-invariant in x, so any reasonable scale is mathematically fine --
    # what matters is maximizing Σx² headroom against the hardware's floor).
    scale = np.maximum(np.max(np.abs(x_rows), axis=0), 1e-8) / 127.0
    x_i8 = np.clip(np.round(x_rows / scale), -127, 127).astype(np.int8)

    if sumsq_log is not None:
        groups = x_i8.astype(np.int64).reshape(-1, 8)
        sumsq_log.extend(np.sum(groups * groups, axis=1).tolist())

    if use_fixed is None:
        use_fixed = USE_FIXED_RMSNORM
    hw_fn = rmsnorm_hw_signguard_fixed_batch if use_fixed else rmsnorm_hw_batch
    out_i8 = hw_fn(x_i8)                                  # (seq_len, dim) int8, Q4.4
    ratio = out_i8.astype(np.float64) * _RMSNORM_OUT_SCALE  # ~= x[k] / rms(x_group)
    y = ratio * weight + bias
    return y[0] if was_1d else y


def _block(x, wf, w8, wscale, cfg, i, rt, real_gelu, real_attn, real_av, real_score, real_score_pt, real_score_sq, real_score_wide, real_linear, real_rmsnorm, real_softmax, real_softmax_only, real_streaming_softmax, score_scale):
    seq_len = cfg.seq_len

    if real_rmsnorm:
        X_norm = _rmsnorm_real(x, wf.norm1_weight[i], wf.norm1_bias[i])
    else:
        X_norm = np.stack([_layernorm_vec(x[s], wf.norm1_weight[i], wf.norm1_bias[i]) for s in range(seq_len)])
    X_norm = rt(X_norm, f"L{i}_ln1")

    def linear(W_f, W_i8, b_f, in_val, in_key, wname, out_key):
        if real_linear:
            # Same conflict as the score dot product: this matmul CONTRACTS
            # over the per-channel axis of in_val, and W_i8 is per-TENSOR
            # quantized (one scale for the whole weight matrix) -- mixing a
            # per-channel-scaled activation with a per-tensor-scaled weight
            # inside one raw int8 MAC has no valid single post-hoc multiplier.
            # Fixed the same way the score problem was fixed: revert the
            # ACTIVATION to a per-tensor (dynamic) scale just for this one
            # matmul, avoiding the conflict entirely -- confirmed to fully
            # recover accuracy for the analogous score case (80.0% vs 63.3%
            # for the naive mixed-scale version, at n=30 -- see
            # docs/vit_inference_completion_plan.md).
            scale_in_pt = max(np.max(np.abs(in_val)), 1e-8) / 127.0
            in_i8 = np.clip(np.round(in_val / scale_in_pt), -127, 127).astype(np.int8)
            acc = in_i8.astype(np.int32) @ W_i8.T.astype(np.int32)
            y_f = acc.astype(np.float64) * (wscale[wname] * scale_in_pt) + b_f
        else:
            y_f = in_val @ W_f.T + b_f
        return rt(y_f, out_key)

    Q = linear(wf.W_Q[i], w8["W_Q"][i], wf.b_Q[i], X_norm, f"L{i}_ln1", f"layer_{i}_W_Q", f"L{i}_Q")
    K = linear(wf.W_K[i], w8["W_K"][i], wf.b_K[i], X_norm, f"L{i}_ln1", f"layer_{i}_W_K", f"L{i}_K")
    V = linear(wf.W_V[i], w8["W_V"][i], wf.b_V[i], X_norm, f"L{i}_ln1", f"layer_{i}_W_V", f"L{i}_V")

    if real_attn:
        scale_Q, scale_K, scale_V = rt.scales[f"L{i}_Q"], rt.scales[f"L{i}_K"], rt.scales[f"L{i}_V"]
        Q_i8, K_i8, V_i8 = _quantize_pc(Q, scale_Q), _quantize_pc(K, scale_K), _quantize_pc(V, scale_V)
        fa_cfg = FlashAttnCfg(seq_len=seq_len, head_dim=cfg.head_dim,
                              score_mult=SCALES[f"L{i}_score"][0], score_shift=SCALES[f"L{i}_score"][1],
                              attn_mult=SCALES[f"L{i}_attn"][0], attn_shift=SCALES[f"L{i}_attn"][1])
        head_out_i8 = np.zeros_like(x)
        for h in range(cfg.n_heads):
            hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
            K_h, V_h_T = K_i8[:, hb:he].copy(), V_i8[:, hb:he].T.copy()
            for s in range(seq_len):
                head_out_i8[s, hb:he] = flash_attn_query(Q_i8[s, hb:he], K_h, V_h_T, fa_cfg)
        # flash_attn_query's own int8 output convention isn't the same as
        # this experiment's per-channel float calibration -- dequantize
        # with our own freshly-calibrated per-channel attn scale instead.
        head_out = _dequantize_pc(head_out_i8, rt.scales[f"L{i}_attn"])
    elif real_av:
        # Isolates the value-weighted sum only: scores/softmax stay exact
        # float (the score dot product CONTRACTS over head_dim, the
        # per-channel axis for Q/K -- expected to be unsafe, tested
        # separately via --real-attn). attn@V contracts over the SEQUENCE
        # axis instead; V's per-channel scale doesn't depend on that summed
        # index, so it factors out of the sum cleanly -- a real int32 MAC on
        # raw int8 codes, rescaled per-channel only after accumulation.
        scale_V = rt.scales[f"L{i}_V"]
        V_i8 = _quantize_pc(V, scale_V)
        head_out = np.zeros_like(x)
        for h in range(cfg.n_heads):
            hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
            scale = 1.0 / np.sqrt(cfg.head_dim)
            scores = Q[:, hb:he] @ K[:, hb:he].T * scale
            attn = _float_softmax(scores, axis=-1)                       # (seq, seq), sums to 1 per row
            attn_i8 = np.clip(np.round(attn * 127.0), 0, 127).astype(np.int32)
            acc = attn_i8 @ V_i8[:, hb:he].astype(np.int32)               # (seq, head_dim) int32, real MAC
            head_out[:, hb:he] = acc.astype(np.float64) * (scale_V[hb:he] / 127.0)
    elif real_softmax_only:
        # Cleanly isolates the real CPU/firmware softmax_row (the one
        # ViT-Tiny's actual flash-attention firmware uses -- NOT softmax_hw,
        # the separate RTL VPU primitive, which is fixed to exactly 8
        # elements and can't take a 197-long attention row at all). Score
        # and V stay exact float; only the softmax step goes through the
        # real op. This is the paper's "baseline+SoftMax-only" row -- unlike
        # the real_score_pt+real_softmax combination used elsewhere in this
        # investigation, this does NOT also fix the score computation, so
        # it isolates softmax_row's own cost on an otherwise-exact-float
        # attention path.
        head_out = np.zeros_like(x)
        for h in range(cfg.n_heads):
            hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
            scale = 1.0 / np.sqrt(cfg.head_dim)
            scores_f = Q[:, hb:he] @ K[:, hb:he].T * scale   # (seq_q, seq_k), already in "nats" domain
            scores_i8 = np.clip(np.round(scores_f), -127, 127).astype(np.int8)
            attn_i8 = np.stack([softmax_row(scores_i8[q]) for q in range(seq_len)])
            attn = attn_i8.astype(np.float64) / 127.0
            head_out[:, hb:he] = attn @ V[:, hb:he]
    elif real_streaming_softmax:
        # Real softmax_hw (the genuine RTL "shared datapath" primitive)
        # composed via the intended streaming design, in an otherwise
        # exact-float attention path -- see _streaming_softmax_hw_row().
        head_out = np.zeros_like(x)
        for h in range(cfg.n_heads):
            hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
            scale = 1.0 / np.sqrt(cfg.head_dim)
            scores_f = Q[:, hb:he] @ K[:, hb:he].T * scale
            attn = np.stack([_streaming_softmax_hw_row(scores_f[q]) for q in range(seq_len)])
            head_out[:, hb:he] = attn @ V[:, hb:he]
    elif real_score:
        # Isolates the score dot product only: softmax and attn@V stay
        # exact float. This CONTRACTS over head_dim, the per-channel axis
        # for Q/K -- the predicted mixed-scale conflict (each contracted
        # element carries a different implicit scale, not recoverable by
        # one post-hoc requantizer multiply).
        if real_score_pt:
            # Cheap fallback/floor check: revert Q/K to a single shared
            # scalar scale (one per tensor, dynamic oracle) JUST for this
            # step, avoiding the mixed-scale conflict entirely at the cost
            # of losing per-channel resolution for Q/K specifically. The
            # existing SCALES['L{i}_score'] mult/shift was calibrated for a
            # DIFFERENT (per-tensor, calibration-time) Q/K scale assumption
            # -- reusing it here would confound this test with a stale-
            # calibration mismatch, not the thing we're isolating. Derive a
            # fresh (mult, shift) on the fly instead, sized to this batch's
            # own accumulator range (same method as derive_requant).
            # CONFIRMED as the WINNING fix, once a real bug in this test
            # harness (a missing 1/sqrt(head_dim) attention-scaling factor)
            # was found and corrected: 24/30 (80.0%) vs the naive mixed-scale
            # version's 19/30 (63.3%) at n=30 -- matches/exceeds the float
            # baseline. See docs/vit_inference_completion_plan.md. (An
            # earlier, pre-bugfix run of this branch wrongly looked worse
            # than naive -- that was the harness bug, not a property of this
            # approach.)
            scale_Q = max(np.max(np.abs(Q)), 1e-8) / 127.0
            scale_K = max(np.max(np.abs(K)), 1e-8) / 127.0
            Q_i8 = np.clip(np.round(Q / scale_Q), -127, 127).astype(np.int8)
            K_i8 = np.clip(np.round(K / scale_K), -127, 127).astype(np.int8)
            head_out = np.zeros_like(x)
            for h in range(cfg.n_heads):
                hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
                acc = K_i8[:, hb:he].astype(np.int32) @ Q_i8[:, hb:he].T.astype(np.int32)
                max_int32 = max(float(np.max(np.abs(acc))), 1.0)
                shift = min(max(0, int(np.ceil(np.log2(max_int32 / 127.0)))) + 7, 30)
                mult = max(1, int(round(127.0 * (1 << shift) / max_int32)))
                dequant_scale = (max_int32 * scale_Q * scale_K) / 127.0 * (1.0 / np.sqrt(cfg.head_dim))
                scores_i8 = _quant_arr(acc, mult, shift)
                scores_f = (scores_i8.astype(np.float64) * dequant_scale).T
                if real_softmax:
                    # Isolate the real HW Q24-LUT softmax (tr_softmax_row /
                    # softmax_row) on top of the already-fixed score
                    # computation. softmax_row's EXP_LUT is a FIXED hardware
                    # domain, not something a data-adaptive scale should feed
                    # -- EXP_LUT[k] = round(exp(-k) * 2^24) treats the int8
                    # code DIFFERENCE k as a raw integer count of *nats*
                    # directly (entries >= 18 nats are hard zero). scores_f is
                    # already the correctly 1/sqrt(head_dim)-scaled float
                    # score, i.e. already in the same "nats" units the model
                    # was trained in (that scaling is exactly what keeps
                    # dot-product logits in a sane softmax temperature range)
                    # -- its real spread measures ~5-10 nats per row, so it
                    # fits int8 directly with NO further scaling needed.
                    # Using an adaptive max-normalize-to-127 scale instead
                    # (first attempt) was the exact same class of bug as
                    # GELU's fc1_scale: it spread the row across the full
                    # +-127 range, pushing ~99% of keys past the 18-nat
                    # cutoff into hard zero and collapsing softmax to
                    # near-single-key attention -- see
                    # docs/vit_inference_completion_plan.md.
                    scores_sm_i8 = np.clip(np.round(scores_f), -127, 127).astype(np.int8)
                    attn_i8 = np.stack([softmax_row(scores_sm_i8[q]) for q in range(seq_len)])
                    attn = attn_i8.astype(np.float64) / 127.0
                else:
                    attn = _float_softmax(scores_f, axis=-1)
                head_out[:, hb:he] = attn @ V[:, hb:he]
        elif real_score_sq:
            # SmoothQuant-style fix: don't migrate Q/K's VALUES at all --
            # instead choose PER-CHANNEL quantization scales scale_Q'[d],
            # scale_K'[d] subject to the constraint that their PRODUCT is a
            # single constant C for every channel d (not their individual
            # values). Since true_score = sum_d(Q[d]*K[d])
            #   = sum_d(Q_i8[d]*scale_Q'[d] * K_i8[d]*scale_K'[d])
            #   = C * sum_d(Q_i8[d]*K_i8[d])   (when scale_Q'[d]*scale_K'[d)=C for all d)
            #   = C * acc
            # this is EXACT algebra (no mixed-scale approximation) with a
            # single scalar dequant after a genuine int32 MAC -- while still
            # giving each channel a data-aware share of resolution: C is set
            # to the geometric mean of range_Q[d]*range_K[d]/127^2, so a
            # "typical" channel gets ~full 127-level resolution and only
            # channels whose range PRODUCT deviates from that typical value
            # lose resolution/clip -- unlike the flat per-tensor fallback,
            # which forces EVERY channel to the single worst-case scale.
            range_Q = rt.scales[f"L{i}_Q"] * 127.0
            range_K = rt.scales[f"L{i}_K"] * 127.0
            prod = np.maximum(range_Q * range_K, 1e-12)
            C = float(np.exp(np.mean(np.log(prod)))) / (127.0 ** 2)
            scale_Q_sq = C * range_Q / np.maximum(range_K, 1e-12)
            scale_K_sq = C * range_K / np.maximum(range_Q, 1e-12)
            scale_Q2 = np.sqrt(np.maximum(scale_Q_sq, 1e-24))
            scale_K2 = np.sqrt(np.maximum(scale_K_sq, 1e-24))
            Q_i8 = np.clip(np.round(Q / scale_Q2), -127, 127).astype(np.int8)
            K_i8 = np.clip(np.round(K / scale_K2), -127, 127).astype(np.int8)
            head_out = np.zeros_like(x)
            for h in range(cfg.n_heads):
                hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
                acc = K_i8[:, hb:he].astype(np.int32) @ Q_i8[:, hb:he].T.astype(np.int32)   # (seq_k, seq_q)
                scores_f = (acc.astype(np.float64) * C * (1.0 / np.sqrt(cfg.head_dim))).T    # (seq_q, seq_k)
                attn = _float_softmax(scores_f, axis=-1)
                head_out[:, hb:he] = attn @ V[:, hb:he]
        elif real_score_wide:
            # Same per-channel approach as the naive branch (mixed-scale
            # conflict still architecturally present -- widening bits
            # doesn't remove it), but Q/K are quantized to a much finer
            # resolution (16-bit, same dynamic range, ~256x smaller LSB)
            # instead of 8-bit. Tests whether the naive approach's cost was
            # dominated by coarse 8-bit rounding on top of the mixed-scale
            # error, rather than the mixed-scale conflict itself -- the
            # naive 8-bit version already tolerates the conflict reasonably
            # (10/30), so finer resolution might close most of the
            # remaining gap without needing to solve the conflict exactly.
            WIDE_MAX = 32767
            scale_Q = rt.scales[f"L{i}_Q"] / 256.0
            scale_K = rt.scales[f"L{i}_K"] / 256.0
            Q_i16 = np.clip(np.round(Q / scale_Q), -WIDE_MAX, WIDE_MAX).astype(np.int32)
            K_i16 = np.clip(np.round(K / scale_K), -WIDE_MAX, WIDE_MAX).astype(np.int32)
            head_out = np.zeros_like(x)
            for h in range(cfg.n_heads):
                hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
                acc = K_i16[:, hb:he].astype(np.int64) @ Q_i16[:, hb:he].T.astype(np.int64)   # (seq_k, seq_q)
                # Dequant: acc's implicit per-term scale is scale_Q[d]*scale_K[d],
                # which still varies with d (same conflict as the naive case) --
                # approximate with the mean product across channels, same spirit
                # as the naive branch's calibrated score_scale but derived fresh
                # here since scale_Q/scale_K changed (finer LSB).
                mean_scale_prod = float(np.mean(scale_Q[hb:he] * scale_K[hb:he]))
                mean_scale_prod *= 1.0 / np.sqrt(cfg.head_dim)   # standard scaled-dot-product-attention factor
                scores_f = (acc.astype(np.float64) * mean_scale_prod).T                       # (seq_q, seq_k)
                attn = _float_softmax(scores_f, axis=-1)
                head_out[:, hb:he] = attn @ V[:, hb:he]
        else:
            # Naive per-channel: same self-consistent direct-dequant style as
            # pt/sq/wide above (mean per-channel scale product * the standard
            # 1/sqrt(head_dim) attention factor) -- NOT calibrate_vit_tiny.py's
            # SCALES['L{i}_score'], which is calibrated from the UNSCALED raw
            # QK^T dot product (no 1/sqrt(head_dim) in its own derivation);
            # combining that with this script's OWN score_scale (calibrated
            # from the SCALED dot product) mixed two different conventions --
            # a real bug in this diagnostic, caught when --real-score-wide's
            # result looked implausible. Fixed here for a fair, self-consistent
            # comparison across all four real-score variants.
            scale_Q, scale_K = rt.scales[f"L{i}_Q"], rt.scales[f"L{i}_K"]
            Q_i8 = np.clip(np.round(Q / scale_Q), -127, 127).astype(np.int8)
            K_i8 = np.clip(np.round(K / scale_K), -127, 127).astype(np.int8)
            head_out = np.zeros_like(x)
            for h in range(cfg.n_heads):
                hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
                acc = K_i8[:, hb:he].astype(np.int32) @ Q_i8[:, hb:he].T.astype(np.int32)   # (seq_k, seq_q)
                mean_scale_prod = float(np.mean(scale_Q[hb:he] * scale_K[hb:he]))
                mean_scale_prod *= 1.0 / np.sqrt(cfg.head_dim)
                scores_f = (acc.astype(np.float64) * mean_scale_prod).T                     # (seq_q, seq_k)
                attn = _float_softmax(scores_f, axis=-1)
                head_out[:, hb:he] = attn @ V[:, hb:he]
    else:
        head_out = np.zeros_like(x)
        for h in range(cfg.n_heads):
            hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
            scale = 1.0 / np.sqrt(cfg.head_dim)
            scores = Q[:, hb:he] @ K[:, hb:he].T * scale
            attn = _float_softmax(scores, axis=-1)
            head_out[:, hb:he] = attn @ V[:, hb:he]
    head_out = rt(head_out, f"L{i}_attn")

    proj = linear(wf.W_O[i], w8["W_O"][i], wf.b_O[i], head_out, f"L{i}_attn", f"layer_{i}_W_O", f"L{i}_oproj")
    x = x + proj
    x = rt(x, f"L{i}_x_postattn")

    if real_rmsnorm:
        X_norm2 = _rmsnorm_real(x, wf.norm2_weight[i], wf.norm2_bias[i])
    else:
        X_norm2 = np.stack([_layernorm_vec(x[s], wf.norm2_weight[i], wf.norm2_bias[i]) for s in range(seq_len)])
    X_norm2 = rt(X_norm2, f"L{i}_ln2")

    pre_gelu = linear(wf.W_gate[i], w8["W_gate"][i], wf.b_gate[i], X_norm2, f"L{i}_ln2", f"layer_{i}_W_gate", f"L{i}_pre_gelu")

    if real_gelu:
        # gelu_hw() bakes in a FIXED hardware-assumed input scale (Q4.4,
        # 1/16 -- confirmed by the existing per-tensor fc1_scale calibration
        # clustering right around 0.05-0.065 across all 12 layers). GELU is
        # not scale-covariant, so feeding it codes derived from our own
        # per-channel calibrated scale (tuned for THIS channel's own range,
        # not the hardware's fixed assumption) applies the wrong nonlinearity
        # shape per channel. Rescale into/out of the hardware's fixed domain
        # around the LUT call instead of using the per-channel scale directly.
        pg_i8 = _quantize_pc(pre_gelu, HW_GELU_SCALE)
        ffn_h_i8 = gelu_hw(pg_i8)
        ffn_h = _dequantize_pc(ffn_h_i8, HW_GELU_SCALE)
    else:
        ffn_h = _float_gelu(pre_gelu)
    ffn_h = rt(ffn_h, f"L{i}_ffn_h")

    ffn_out = linear(wf.W_down[i], w8["W_down"][i], wf.b_down[i], ffn_h, f"L{i}_ffn_h", f"layer_{i}_W_down", f"L{i}_ffn_out")
    x = x + ffn_out
    x = rt(x, f"L{i}_x_postffn")
    return x


def forward(img_uint8, wf, w8, wscale, cfg, rt, real_gelu, real_attn, real_av, real_score, real_score_pt, real_score_sq, real_score_wide, real_linear, real_rmsnorm, real_softmax, real_softmax_only, real_streaming_softmax, score_scale=None):
    img = preprocess(img_uint8)
    patches = extract_patches(img, cfg)
    x_p = patches @ wf.W_patch.T + wf.b_patch
    x_p = rt(x_p, "patch_embed")
    x = np.vstack([wf.cls_token[None], x_p]) + wf.pos_embed
    x = rt(x, "embed")
    for i in range(cfg.n_layers):
        x = _block(x, wf, w8, wscale, cfg, i, rt, real_gelu, real_attn, real_av, real_score, real_score_pt, real_score_sq, real_score_wide, real_linear, real_rmsnorm, real_softmax, real_softmax_only, real_streaming_softmax, score_scale)
    cls_norm = _layernorm_vec(x[0], wf.norm_weight, wf.norm_bias)
    logits = cls_norm @ wf.W_head.T + wf.b_head
    return logits


def calibrate_static_scales(files, wf, w8, wscale, cfg):
    """Calibrate every checkpoint's per-channel scale from the exact-float
    forward pass (real_gelu/attn/linear all False), same methodology as
    per_channel_probe.py -- independent of which stages end up 'real' later."""
    stats = {}
    rt = make_calibration_roundtrip(stats)
    for fname in files:
        img = load_image(os.path.join(IMG_DIR, fname))
        forward(img, wf, w8, wscale, cfg, rt, False, False, False, False, False, False, False, False, False, False, False, False)
    return {k: np.maximum(v, 1e-8) / 127.0 for k, v in stats.items()}


def calibrate_score_scales(files, wf, cfg):
    """Scalar (not per-channel -- scores are indexed by token pairs, not
    feature channel) max-abs of the true float Q.K score matrix per layer,
    for dequantizing the real int8 score dot product in --real-score."""
    max_abs = {i: 0.0 for i in range(cfg.n_layers)}
    for fname in files:
        img = load_image(os.path.join(IMG_DIR, fname))
        imgp = preprocess(img)
        patches = extract_patches(imgp, cfg)
        x_p = patches @ wf.W_patch.T + wf.b_patch
        x = np.vstack([wf.cls_token[None], x_p]) + wf.pos_embed
        for i in range(cfg.n_layers):
            seq_len = cfg.seq_len
            X_norm = np.stack([_layernorm_vec(x[s], wf.norm1_weight[i], wf.norm1_bias[i]) for s in range(seq_len)])
            Q = X_norm @ wf.W_Q[i].T + wf.b_Q[i]
            K = X_norm @ wf.W_K[i].T + wf.b_K[i]
            V = X_norm @ wf.W_V[i].T + wf.b_V[i]
            head_out = np.zeros_like(x)
            for h in range(cfg.n_heads):
                hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
                scale = 1.0 / np.sqrt(cfg.head_dim)
                scores = Q[:, hb:he] @ K[:, hb:he].T * scale
                max_abs[i] = max(max_abs[i], float(np.max(np.abs(scores))))
                attn = _float_softmax(scores, axis=-1)
                head_out[:, hb:he] = attn @ V[:, hb:he]
            proj = head_out @ wf.W_O[i].T + wf.b_O[i]
            x = x + proj
            X_norm2 = np.stack([_layernorm_vec(x[s], wf.norm2_weight[i], wf.norm2_bias[i]) for s in range(seq_len)])
            ffn_h = _float_gelu(X_norm2 @ wf.W_gate[i].T + wf.b_gate[i])
            x = x + (ffn_h @ wf.W_down[i].T + wf.b_down[i])
    return {i: max(v, 1e-8) / 127.0 for i, v in max_abs.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--real-gelu", action="store_true")
    ap.add_argument("--real-attn", action="store_true")
    ap.add_argument("--real-av", action="store_true")
    ap.add_argument("--real-score", action="store_true")
    ap.add_argument("--real-score-pt", action="store_true")
    ap.add_argument("--real-score-sq", action="store_true")
    ap.add_argument("--real-score-wide", action="store_true")
    ap.add_argument("--real-linear", action="store_true")
    ap.add_argument("--real-rmsnorm", action="store_true")
    ap.add_argument("--real-softmax", action="store_true")
    ap.add_argument("--real-softmax-only", action="store_true")
    ap.add_argument("--real-streaming-softmax", action="store_true")
    args = ap.parse_args()

    labels = {}
    with open(os.path.join(IMG_DIR, "labels.csv")) as f:
        for row in csv.DictReader(f):
            labels[row["filename"]] = int(row["class_index"])
    files = sorted(labels.keys())[:args.n]

    wf = _load_float_weights()
    w8 = _load_int8_weights()
    wscale = _load_weight_scales()
    cfg = VIT_TINY_CFG

    print(f"Calibrating static per-channel scales on the same {len(files)} images...")
    static_scales = calibrate_static_scales(files, wf, w8, wscale, cfg)

    rt = make_static_pc_roundtrip(static_scales)
    rt.scales = static_scales

    score_scale = None
    if args.real_score and not args.real_score_pt and not args.real_score_sq and not args.real_score_wide:
        print("Calibrating scalar per-layer score scales...")
        score_scale = calibrate_score_scales(files, wf, cfg)

    flags = []
    if args.real_gelu: flags.append("real_gelu")
    if args.real_attn: flags.append("real_attn")
    if args.real_av: flags.append("real_av")
    if args.real_score:
        suffix = ("_pt" if args.real_score_pt else "_sq" if args.real_score_sq else
                 "_wide" if args.real_score_wide else "")
        flags.append("real_score" + suffix)
    if args.real_linear: flags.append("real_linear")
    if args.real_rmsnorm: flags.append("real_rmsnorm")
    if args.real_softmax: flags.append("real_softmax")
    if args.real_softmax_only: flags.append("real_softmax_only")
    if args.real_streaming_softmax: flags.append("real_streaming_softmax")
    label = "+".join(flags) if flags else "all-float baseline (per-channel static boundaries)"
    print(f"\nVariant: {label}")

    correct = 0
    for fname in files:
        img = load_image(os.path.join(IMG_DIR, fname))
        logits = forward(img, wf, w8, wscale, cfg, rt, args.real_gelu, args.real_attn, args.real_av,
                         args.real_score, args.real_score_pt, args.real_score_sq, args.real_score_wide,
                         args.real_linear, args.real_rmsnorm, args.real_softmax, args.real_softmax_only,
                         args.real_streaming_softmax, score_scale)
        pred = int(np.argmax(logits))
        correct += int(pred == labels[fname])
    n = len(files)
    print(f"top-1={correct}/{n} ({100*correct/n:.1f}%)")


if __name__ == "__main__":
    main()
