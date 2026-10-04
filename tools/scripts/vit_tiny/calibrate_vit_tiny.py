#!/usr/bin/env python3
"""
scripts/vit_tiny/calibrate_vit_tiny.py — Derive per-layer INT8 requantizer scales (Phase 5c).

Usage:
  python3 tools/scripts/vit_tiny/calibrate_vit_tiny.py [--n-calib N]

Prerequisites:
  python3 tools/scripts/vit_tiny/export_vit_tiny.py   (produces tools/data/vit_tiny/)

Outputs:
  tools/data/scales.h    — C header with per-layer LAYER_*_MULT/SHIFT arrays
  tools/data/scales.py   — Python dict (imported by other scripts)

Algorithm (roadmap §5c / §8.10; per-channel activations per
docs/vit_inference_completion_plan.md's root-cause finding -- a single
per-tensor scale for the whole output was the dominant cause of the
deployed pipeline's 0% top-1; per-channel matches the validated 84% oracle):
  1. Load timm pretrained model; register PyTorch hooks on all Linear layers.
  2. Run N_CALIB synthetic random images through the model.
  3. For each linear layer, record the float input, weight, and output tensors.
  4. For each requantizer point, derive a PER-OUTPUT-CHANNEL (mult, shift):
       scale_W     = max(|W|) / 127               (weight quantization scale, per-tensor)
       scale_x     = percentile_99(|x|) / 127     (input scale -- sizes the
                     operating range only; forward_int8() re-derives a FRESH
                     per-tensor dynamic input scale at runtime instead of
                     using this one, since the matmul contracts over the
                     channel axis -- see process_linear()'s docstring)
       max_float_acc[c] = percentile_99(|y[:, c]|) (PER-CHANNEL float output magnitude)
       max_int32_acc[c] = max_float_acc[c] / (scale_W * scale_x)
       shift[c] = ceil(log2(max_int32_acc[c] / 127))
       mult[c]  = round(127 * 2^shift[c] / max_int32_acc[c])
  5. For attention scores: reconstruct Q, K from fused QKV hook data; compute
     all pairwise dot products; derive score_mult/score_shift (stays SCALAR --
     indexed by token pairs, not feature channel).
     For attention output: compute softmax(scores) @ V_float; derive attn_mult/attn_shift
     (also scalar, analytic).

Note on QKV split: timm uses a fused qkv.weight [576, 192].  We split this into
W_Q/W_K/W_V [192, 192] each.  scale_W for the projection uses the max over the
full fused weight (conservative; could be split per Q/K/V for finer calibration).
"""

import os, sys, math, argparse
from collections import defaultdict
from typing import Optional
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
W_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny")

# gelu_hw()'s fixed hardware-assumed input/output scale (Q4.4, FRAC_W=4 in
# tr_math_model.hpp -> 1/16). GELU is not scale-covariant, so fc1_scale (the
# pre-GELU requantizer target) must match this fixed domain, not whatever
# scale best fits each layer's own percentile-99 range -- see process_linear's
# force_scale docstring below.
HW_GELU_SCALE = 1.0 / 16.0


# ── Requantizer parameter derivation ─────────────────────────────────────────

def derive_requant(max_abs_int32: float) -> tuple[int, int]:
    """
    Derive (mult, shift) s.t. clip((acc * mult) >> shift, -128, 127) maps
    max_abs_int32 to ≈ 127.

    We add 7 bits of headroom so mult ∈ [64, 16383] for better precision
    at low max_abs values.
    """
    if max_abs_int32 < 1.0:
        return 1, 0
    log_ratio = math.log2(max_abs_int32 / 127.0)
    base_shift = max(0, math.ceil(log_ratio))
    shift = min(base_shift + 7, 30)           # 7 bits of mult precision
    mult  = max(1, int(round(127.0 * (1 << shift) / max_abs_int32)))
    # Guard against int32 overflow in firmware
    while mult > 0x7FFF and shift > 0:
        shift -= 1
        mult = max(1, int(round(127.0 * (1 << shift) / max_abs_int32)))
    return mult, shift


def _percentile_max(arrays: list, p: float = 99.9) -> float:
    """p-th percentile of the absolute values across all arrays."""
    all_flat = np.concatenate([a.ravel() for a in arrays])
    return float(np.percentile(np.abs(all_flat), p))


def _percentile_max_pc(arrays: list, p: float = 99.9) -> np.ndarray:
    """Per-channel (last-axis) version of _percentile_max(): arrays are each
    (..., C); returns (C,) -- the p-th percentile of |x| independently per
    channel, pooling all samples across all arrays/images/tokens for that
    channel. This is the per-channel generalization of calibrate()'s
    existing per-tensor scale derivation -- see
    docs/vit_inference_completion_plan.md's "per-channel, not per-tensor"
    finding (per-tensor: 0% top-1; per-channel static: matches the 84%
    oracle)."""
    flat = np.concatenate([a.reshape(-1, a.shape[-1]) for a in arrays], axis=0)
    return np.percentile(np.abs(flat), p, axis=0).astype(np.float64)


def derive_requant_pc(max_abs_int32_pc: np.ndarray) -> tuple:
    """Per-channel derive_requant(): one (mult, shift) pair per channel.
    Returns (mult_arr, shift_arr), each shape (C,) int64."""
    mults = np.empty(len(max_abs_int32_pc), dtype=np.int64)
    shifts = np.empty(len(max_abs_int32_pc), dtype=np.int64)
    for c, m in enumerate(max_abs_int32_pc):
        mults[c], shifts[c] = derive_requant(float(m))
    return mults, shifts


# ── Calibration ───────────────────────────────────────────────────────────────

def calibrate(n_calib: int = 64, images_dir: str = None) -> dict:
    """
    Run n_calib random images through the timm model; derive per-layer scales.

    images_dir: if given, calibrate on real photos from this folder instead
        of uniform random noise (see the [k]-seeded rng.integers(...) call
        below). Random noise has none of a real photo's spatial correlation
        (smooth patches, edges, natural color statistics), so activation
        distributions it produces at every layer can be systematically
        unrepresentative of what real inputs produce -- every derived scale
        can look individually reasonable (each is a real percentile-99 value)
        while being simultaneously wrong for real images. Suspected root
        cause of forward_int8() scoring 0/50 on real labeled images while
        forward_float() scores 82% -- see the ViT-Tiny INT8 accuracy PoC
        investigation notes.

    Returns (scales, op_scales, ln_scales):
      scales    : dict mapping scale-name -> (mult, shift), for the XBOX HW matmuls.
      op_scales : dict mapping scale-name -> float scale_y, for software bias-add.
      ln_scales : dict mapping scale-name -> float scale, for software LayerNorm
                  output requantization ('L{i}_ln1', 'L{i}_ln2', 'final_norm').
    """
    import torch
    import timm

    print(f"[calibrate] Loading timm model...")
    model = timm.create_model("vit_tiny_patch16_224", pretrained=True)
    model.eval()

    cfg_timm = model.default_cfg
    n_heads  = 3
    head_dim = 64
    seq_len  = 197

    # ── Register hooks ────────────────────────────────────────────────────────
    hook_data: dict = defaultdict(list)
    handles   = []

    def make_hook(name: str):
        def _hook(module, inp, out):
            hook_data[name].append({
                "x": inp[0].detach().float().cpu().numpy(),
                "w": module.weight.detach().float().cpu().numpy(),
                "y": out.detach().float().cpu().numpy(),
            })
        return _hook

    # Patch embedding (conv → unfold, treated as Linear)
    handles.append(model.patch_embed.proj.register_forward_hook(make_hook("patch_embed")))

    for i in range(12):
        b = model.blocks[i]
        handles.append(b.attn.qkv.register_forward_hook(make_hook(f"L{i}_qkv")))
        handles.append(b.attn.proj.register_forward_hook(make_hook(f"L{i}_oproj")))
        handles.append(b.mlp.fc1.register_forward_hook(make_hook(f"L{i}_fc1")))
        handles.append(b.mlp.fc2.register_forward_hook(make_hook(f"L{i}_fc2")))

    # model.head's input is model.norm's output (the final LayerNorm) --
    # capture it to derive the final-norm requantization scale below.
    handles.append(model.head.register_forward_hook(make_hook("head")))

    # ── Run calibration images ────────────────────────────────────────────────
    data_cfg   = timm.data.resolve_model_data_config(model)
    transforms = timm.data.create_transform(**data_cfg, is_training=False)
    from PIL import Image

    if images_dir:
        files = sorted(f for f in os.listdir(images_dir)
                       if f.lower().endswith((".jpg", ".jpeg", ".png")))[:n_calib]
        print(f"[calibrate] Running {len(files)} REAL calibration images from {images_dir}...")
        with torch.no_grad():
            for fname in files:
                img_pil = Image.open(os.path.join(images_dir, fname)).convert("RGB")
                x_t = transforms(img_pil).unsqueeze(0)
                model(x_t)
    else:
        print(f"[calibrate] Running {n_calib} random calibration images...")
        with torch.no_grad():
            for k in range(n_calib):
                rng = np.random.default_rng(k)
                img_np = rng.integers(0, 256, (224, 224, 3), dtype=np.uint8)
                img_pil = Image.fromarray(img_np)
                x_t = transforms(img_pil).unsqueeze(0)
                model(x_t)

    for h in handles:
        h.remove()

    # ── Derive scales for each layer ──────────────────────────────────────────
    scales: dict = {}
    # Float scale_y for each requantizer point (the "float value per int8
    # unit" its output actually represents) -- used by forward_int8 to add
    # linear-layer biases via dequant -> add -> requant around the matmul HW
    # (biases are computed in software, see tools/models/vit_tiny.py).
    op_scales: dict = {}
    # Float scale for the LayerNorm OUTPUT feeding qkv/fc1 (i.e. the scale
    # forward_int8's software LayerNorm should requantize its own output to,
    # so the downstream proj/fc1 matmul's calibrated mult/shift -- which was
    # derived from timm's real LayerNorm output statistics -- stays valid).
    ln_scales: dict = {}

    def process_linear(key_out: str, hook_key: str, split: Optional[str] = None,
                       ln_key: Optional[str] = None,
                       force_scale: Optional[float] = None,
                       pc_percentile: float = 99.9) -> None:
        """
        Compute a PER-OUTPUT-CHANNEL (mult, shift) array for one requantizer
        point from hook data (see docs/vit_inference_completion_plan.md: a
        single per-tensor scale for the whole output tensor was the root
        cause of the 0% top-1 result; per-channel matches the validated
        84% oracle). Weight scale (scale_W) and input scale (scale_x) stay
        per-tensor scalars -- the firmware's INT8xINT8 MAC contracts over the
        input channel axis, and that contraction is only valid when every
        contracted element shares one implicit scale (the completion plan's
        "two exceptions" finding); forward_int8() enforces this by
        re-quantizing this op's ACTUAL input to a fresh per-tensor dynamic
        scale right before calling the matmul, discarding whatever
        (per-channel) scale it inherited from the previous op. scale_x here
        is only used to size a representative mult/shift operating range at
        calibration time, not as the scale forward_int8() will actually use
        at runtime.

        split: if set ('Q','K','V'), take that third of the fused QKV weight/output.
        ln_key: if set, also record this op's (scalar, per-tensor) input
            scale into ln_scales[ln_key] -- this op's input IS a LayerNorm's
            output, and LayerNorm's only consumer is this channel-contracting
            matmul, so -- unlike the matmul's OUTPUT -- there is no reason
            for its own output to be per-channel: it stays the same scalar
            scale this matmul's calibration assumed, exactly as before.
        pc_percentile: percentile used to size each channel's scale (default
            99.9, i.e. ~0.1% of values clip). Attention's Q.K dot product
            was found to be disproportionately sensitive to exactly the
            channels this clips: even 0.106% of Q values clipping collapsed
            exact-float attention output from ~1.0 to 0.54 correlation
            against the true float reference (a handful of outlier channels
            dominate the dot product, a documented transformer phenomenon).
            projQ/projK/projV pass 100.0 (literal max, zero clipping) for
            this reason -- confirmed to restore 0.9999 correlation. See
            docs/vit_inference_completion_plan.md.
        force_scale: if set, IGNORE the data's own percentile range and target
            this exact op_scale for EVERY channel instead. Needed for fc1
            (pre-GELU): gelu_hw() has a hardcoded Q4.4 (1/16) input-scale
            assumption baked into the hardware (see tr_math_model.hpp's
            FRAC_W=4 exp/backbone tables -- GELU is not scale-covariant, so
            its input must be presented in THAT fixed domain for every
            channel, not whatever scale best fits each channel's own data
            range). See block_internals_diagnostic.py for the bug this fixes.
        """
        data = hook_data[hook_key]
        w_full = data[0]["w"]  # (dim_out, dim_in) float32

        if split == "Q":
            dim_out = w_full.shape[0] // 3
            w   = w_full[:dim_out]
            y_s = [d["y"][..., :dim_out] for d in data]
        elif split == "K":
            dim_out = w_full.shape[0] // 3
            w   = w_full[dim_out:2*dim_out]
            y_s = [d["y"][..., dim_out:2*dim_out] for d in data]
        elif split == "V":
            dim_out = w_full.shape[0] // 3
            w   = w_full[2*dim_out:]
            y_s = [d["y"][..., 2*dim_out:] for d in data]
        else:
            w   = w_full
            y_s = [d["y"] for d in data]

        x_s = [d["x"] for d in data]

        # patch_embed.proj is a Conv2d: output is (B, C, H, W); reshape to (N, C)
        if hook_key == "patch_embed":
            y_s = [y.transpose(0, 2, 3, 1).reshape(-1, y.shape[1]) for y in y_s]
            x_s = [x.transpose(0, 2, 3, 1).reshape(-1, x.shape[1]) for x in x_s]

        # L{i}_proj (split=None on a "_qkv" hook): the UNIFIED scale shared by
        # Q, K and V (matmul_q applies it to each one's own 192-wide output
        # separately) -- y_s here is still the full concat(Q,K,V) (576-wide),
        # so the per-channel stat must be taken per POSITION WITHIN ONE THIRD,
        # merging samples across the three qkv slots (not per raw 576
        # position, which would size an array 3x too long for proj_mult/
        # shift's actual consumer). scale_W still uses the full fused weight
        # (unchanged, conservative, per the module docstring).
        if split is None and hook_key.endswith("_qkv"):
            third = w_full.shape[0] // 3
            y_for_pc = [y[..., s*third:(s+1)*third] for y in y_s for s in range(3)]
        else:
            y_for_pc = y_s

        dim_out_n = y_for_pc[0].shape[-1]
        scale_W  = float(np.max(np.abs(w))) / 127.0
        max_x    = _percentile_max(x_s)          # scalar -- sizes the operating range only
        scale_x  = max_x / 127.0
        max_y_pc = _percentile_max_pc(y_for_pc, p=pc_percentile)   # (dim_out_n,) -- the real per-channel target

        # Exported so forward_int8 can rescale this op's ACTUAL input (which
        # may carry some other op's per-channel scale, e.g. oproj's input is
        # attention's output, not a LayerNorm) to the scalar scale THIS
        # matmul's own mult/shift calibration assumed -- the general form of
        # the "two exceptions" fix. Unused when the input is already
        # guaranteed scalar (LayerNorm output into QKV/FFN-gate), harmless
        # either way.
        op_scales[f"{key_out}_in"] = scale_x

        if ln_key is not None:
            ln_scales[ln_key] = _percentile_max(x_s) / 127.0   # scalar -- see docstring

        if scale_W * scale_x < 1e-12:
            scales[key_out] = (np.ones(dim_out_n, np.int64), np.zeros(dim_out_n, np.int64))
            op_scales[key_out] = np.ones(dim_out_n)
            return

        if force_scale is not None:
            target_int32 = (127.0 * force_scale) / (scale_W * scale_x)   # same for every channel
            mult_pc, shift_pc = derive_requant_pc(np.full(dim_out_n, target_int32))
            scales[key_out] = (mult_pc, shift_pc)
            op_scales[key_out] = np.full(dim_out_n, force_scale)
            pct_clipped = 100.0 * np.mean(np.abs(np.concatenate([y.reshape(-1, dim_out_n) for y in y_s])) > 127.0 * force_scale)
            print(f"  {key_out:30s}: max_y_pc=[{max_y_pc.min():.3f}..{max_y_pc.max():.3f}]  "
                  f"forced_scale={force_scale:.4f}  pct_clipped={pct_clipped:.2f}%  "
                  f"→ mult[0]={mult_pc[0]}  shift[0]={shift_pc[0]} (same for all {dim_out_n} channels)")
        else:
            max_int32_pc = max_y_pc / (scale_W * scale_x)
            mult_pc, shift_pc = derive_requant_pc(max_int32_pc)
            scales[key_out] = (mult_pc, shift_pc)
            op_scales[key_out] = max_y_pc / 127.0
            print(f"  {key_out:30s}: max_y_pc=[{max_y_pc.min():.3f}..{max_y_pc.max():.3f}]  "
                  f"→ mult range=[{mult_pc.min()}..{mult_pc.max()}]  shift range=[{shift_pc.min()}..{shift_pc.max()}]")

    print("[calibrate] Patch embedding:")
    process_linear("patch_embed", "patch_embed")

    # Per-layer linear scales
    print("[calibrate] Per-layer scales:")
    for i in range(12):
        print(f"  --- Layer {i} ---")
        # Q/K/V share the fused weight; use unified scale for proj (all 3).
        # ln_key: this op's input is norm1(x) -- record its scale so
        # forward_int8's software LayerNorm requantizes to the same scale
        # this calibration assumed.
        process_linear(f"L{i}_proj", f"L{i}_qkv", ln_key=f"L{i}_ln1")

        # Q/K/V's true output magnitudes diverge meaningfully (measured ~2x
        # on this checkpoint, V smaller than Q/K) -- the shared L{i}_proj
        # scale above sizes itself to the largest of the three (Q/K), which
        # would starve V of int8 precision. Each gets its own per-channel
        # scale instead (wired into forward_int8 -- L{i}_proj itself is now
        # unused there, kept only for the vit_accuracy/ diagnostic scripts
        # that still read it directly).
        #
        # pc_percentile=100.0 (literal max, zero clipping): the Q.K score
        # dot product is disproportionately sensitive to exactly the
        # channels a percentile-tail scale would clip -- see process_linear's
        # pc_percentile docstring.
        process_linear(f"L{i}_projQ", f"L{i}_qkv", split="Q", pc_percentile=100.0)
        process_linear(f"L{i}_projK", f"L{i}_qkv", split="K", pc_percentile=100.0)
        process_linear(f"L{i}_projV", f"L{i}_qkv", split="V", pc_percentile=100.0)

        # Attention scores: Q_float @ K_float dot products
        _derive_score_scales(i, hook_data, n_heads, head_dim, scales, op_scales)

        # Attention output: softmax(scores_float) @ V_float
        _derive_attn_scales(i, hook_data, n_heads, head_dim, seq_len, scales)

        # fc1's input is norm2(x) -- same ln_key rationale as above.
        process_linear(f"L{i}_oproj",   f"L{i}_oproj")
        process_linear(f"L{i}_fc1",     f"L{i}_fc1",     ln_key=f"L{i}_ln2",
                       force_scale=HW_GELU_SCALE)  # ffn_gate (pre-GELU) -- must match gelu_hw()'s fixed domain
        process_linear(f"L{i}_fc2",     f"L{i}_fc2")     # ffn_down

    # Final LayerNorm's output scale (model.head's input = model.norm's output).
    # Per-channel: the head matmul runs in float (vit_tiny.py dequantizes
    # before it), so there's no matmul-input-contraction exception here --
    # per-channel is strictly more accurate with no downside.
    head_x = [d["x"] for d in hook_data["head"]]
    ln_scales["final_norm"] = _percentile_max_pc(head_x) / 127.0

    return scales, op_scales, ln_scales


def _derive_score_scales(i: int, hook_data: dict, n_heads: int,
                         head_dim: int, scales: dict, op_scales: dict) -> None:
    """
    Derive score_mult/score_shift for layer i from captured QKV float outputs.

    ANALYTIC, not percentile-calibrated -- same reasoning as
    _derive_attn_scales below and as the known_issues.md "Bugs already
    fixed #5" domain-mismatch fix for the separate softmax_row routine.

    flash_attn_query's EXP_LUT treats the int8 CODE DIFFERENCE between two
    keys' scores as a direct count of nats (EXP_LUT[k] = round(exp(-k)*2^24),
    exactly 0 for k >= 18). Sizing score_mult/shift so the data's P99.9
    outlier maps to 127 (the same percentile-tail recipe used for ordinary
    per-channel ops) stretches the TYPICAL inter-key score gap far past that
    18-code window: measured directly on this checkpoint, the top1-vs-top2
    code gap exceeds 18 (the runner-up gets exactly zero weight -- pure
    argmax, not a softmax blend) for 60% of (head, query) pairs, with a mean
    gap of ~28 codes. That makes attention output a discontinuous function
    of Q/K (any rounding that flips which key is the argmax swaps the whole
    output) -- this, not per-channel calibration, was the actual cause of
    attention output collapsing even when its Q/K/V inputs are excellent
    (see docs/vit_inference_completion_plan.md's investigation notes).

    The fix: calibrate so ONE int8 code represents ONE real nat (the
    properly 1/sqrt(head_dim)-scaled score, which the model was actually
    trained in -- confirmed elsewhere in this codebase to have a natural
    spread of ~5-10 nats/row) instead of stretching to fill +-127. Verified:
    this brings the top1-vs-top2 gap to mean 1.6, max 8, 0% >= 18 -- a
    proper weighted blend. Outlier scores beyond +-127 nats simply clip,
    which changes nothing functionally (EXP_LUT is already 0 past 18, so an
    argmax winner's own code saturating at 127 instead of some larger true
    value doesn't change who wins or any other key's weight).

    Q/K's PROJ output is per-channel quantized (see process_linear), so
    their actual int8 codes do NOT sit at a shared scalar scale -- this is
    the attention-score "exception" from docs/vit_inference_completion_plan.md:
    the score dot product contracts over head_dim (Q/K's channel axis), so
    forward_int8() must rescale Q/K to a scalar scale (dequant with their
    real per-channel proj_scale, requant to max_Q/127 and max_K/127) right
    before the dot product, discarding the per-channel scale for that one
    step only. Exported here (op_scales[f"L{i}_score_in_Q/K"]) so
    forward_int8 knows what scalar scale to target.
    """
    data = hook_data[f"L{i}_qkv"]
    dim  = data[0]["w"].shape[0] // 3

    # Float max abs values of Q and K outputs (each shape (B, seq, dim)) --
    # only used to size score_in_scale_Q/K (the rescale target for Q/K
    # themselves), NOT to size score_mult/shift (that's analytic, below).
    max_Q = _percentile_max([d["y"][..., :dim]   for d in data])
    max_K = _percentile_max([d["y"][..., dim:2*dim] for d in data])
    op_scales[f"L{i}_score_in_Q"] = max_Q / 127.0
    op_scales[f"L{i}_score_in_K"] = max_K / 127.0

    # Diagnostic only: true (1/sqrt(head_dim)-scaled) score's own P99.9, to
    # report how much tail clipping the analytic nats-domain scale costs.
    score_maxes = []
    for d in data:
        y = d["y"]                              # (B, seq, 576)
        B, N, _ = y.shape
        qkv = y.reshape(B, N, 3, n_heads, head_dim)
        Q_t = qkv[:, :, 0].transpose(0, 2, 1, 3)  # (B, n_heads, N, head_dim)
        K_t = qkv[:, :, 1].transpose(0, 2, 1, 3)
        scores = (Q_t @ K_t.transpose(0, 1, 3, 2)) / math.sqrt(head_dim)  # (B, n_heads, N, N), true nats
        score_maxes.append(float(np.percentile(np.abs(scores), 99.9)))
    max_float_score = max(score_maxes)
    pct_clipped = 100.0 * max(0.0, 1.0 - 127.0 / max_float_score) if max_float_score > 127.0 else 0.0

    # Analytic: size mult/shift so a real score of +-127 nats maps to
    # +-127 -- i.e. one int8 code per nat, no data-adaptive stretching.
    # acc * scale_Q * scale_K / sqrt(head_dim) = 127  =>  acc = target below.
    scale_Q, scale_K = max_Q / 127.0, max_K / 127.0
    target_int32_score = 127.0 * math.sqrt(head_dim) / (scale_Q * scale_K)

    scales[f"L{i}_score"] = derive_requant(target_int32_score)
    print(f"  {'L'+str(i)+'_score':30s}: max_score_f(nats)={max_float_score:.3f}  "
          f"pct_clipped≈{pct_clipped:.2f}%  target_acc={target_int32_score:.1f}  "
          f"→ mult={scales[f'L{i}_score'][0]}  shift={scales[f'L{i}_score'][1]}")


def _derive_attn_scales(i: int, hook_data: dict, n_heads: int,
                        head_dim: int, seq_len: int, scales: dict) -> None:
    """
    Derive attn_mult/attn_shift for layer i.

    In tr_flash_attn_query:
        acc = round(o * 127 / l)   where o = sum_j(e_j * V_int8[j]),  l = sum(e_j)
            = round(weighted_avg(V_int8) * 127)
            ∈ [-127 * 127, 127 * 127]  (since V_int8 ∈ [-127, 127])

    The requantizer maps acc → out_int8; the desired output scale equals V's
    INT8 scale, i.e., out_int8 ≈ weighted_avg(V_int8) ∈ [-127, 127].
    So max_int32_attn = 127^2 = 16129 (analytical, independent of calibration data).
    """
    max_int32_attn = 127.0 * 127.0   # = 16129
    scales[f"L{i}_attn"] = derive_requant(max_int32_attn)
    print(f"  {'L'+str(i)+'_attn':30s}: max_acc(analytic)={max_int32_attn:.0f}  "
          f"→ mult={scales[f'L{i}_attn'][0]}  shift={scales[f'L{i}_attn'][1]}")


# ── Emit C header ─────────────────────────────────────────────────────────────

def emit_header(scales: dict, op_scales: dict, ln_scales: dict, n_layers: int = 12) -> None:
    """Write tools/data/scales.h and tools/data/scales.py.

    PROJ/OPROJ/FFN_GATE/FFN_DOWN/PATCH and their op/ln scales are now
    PER-CHANNEL (one value per output channel, not one per layer) -- see
    process_linear(). SCORE/ATTN stay per-layer scalars: scores are indexed
    by token pairs, not feature channel (see _derive_score_scales's
    docstring), so there is no "channel" axis for them to vary over.

    The C header is NOT yet consumed by firmware (that promotion --
    per-output-channel (mult,shift) in requantize_engine_int's tiling --
    is tracked as follow-on work in docs/vit_inference_completion_plan.md
    and is deliberately out of scope here); it's still emitted for parity
    and for any future firmware integration, using variable-length arrays
    per layer since channel counts differ (192 vs 768 for FFN).
    """
    out_dir = os.path.join(ROOT, "tools", "data")
    os.makedirs(out_dir, exist_ok=True)

    def c_arr_pc(name: str, keys: list, idx: int) -> str:
        """idx=0 -> mult, idx=1 -> shift. One C array per layer (channel count varies)."""
        lines_ = []
        for i, k in enumerate(keys):
            vals = ", ".join(str(int(v)) for v in scales[k][idx])
            lines_.append(f"static const int32_t LAYER_{name}_{i}_{'MULT' if idx == 0 else 'SHIFT'}"
                          f"[{len(scales[k][idx])}] = {{{vals}}};")
        return "\n".join(lines_)

    def c_farr_pc(name: str, keys: list, d: dict) -> str:
        lines_ = []
        for i, k in enumerate(keys):
            vals = ", ".join(f"{v:.8e}f" for v in d[k])
            lines_.append(f"static const float {name}_{i}[{len(d[k])}] = {{{vals}}};")
        return "\n".join(lines_)

    def arr_scalar(name: str, keys: list) -> str:
        vals = ", ".join(str(scales[k][0]) for k in keys)
        return f"static const int32_t LAYER_{name}_MULT[{n_layers}]  = {{{vals}}};"

    def arr_shift_scalar(name: str, keys: list) -> str:
        vals = ", ".join(str(scales[k][1]) for k in keys)
        return f"static const int32_t LAYER_{name}_SHIFT[{n_layers}] = {{{vals}}};"

    proj_keys      = [f"L{i}_proj"  for i in range(n_layers)]
    score_keys     = [f"L{i}_score" for i in range(n_layers)]
    attn_keys      = [f"L{i}_attn"  for i in range(n_layers)]
    oproj_keys     = [f"L{i}_oproj" for i in range(n_layers)]
    fc1_keys       = [f"L{i}_fc1"   for i in range(n_layers)]
    fc2_keys       = [f"L{i}_fc2"   for i in range(n_layers)]
    ln1_keys       = [f"L{i}_ln1"   for i in range(n_layers)]
    ln2_keys       = [f"L{i}_ln2"   for i in range(n_layers)]

    pm_pc, ps_pc = scales["patch_embed"]
    lines = [
        "// AUTO-GENERATED by calibrate_vit_tiny.py -- DO NOT EDIT",
        "// Per-channel arrays (PROJ/OPROJ/FFN_GATE/FFN_DOWN/PATCH, and their",
        "// OP_SCALE/LN_SCALE floats) are not yet consumed by firmware -- see",
        "// docs/vit_inference_completion_plan.md.",
        "#ifndef SCALES_H",
        "#define SCALES_H",
        "#include <stdint.h>",
        "",
        f"#define VIT_N_LAYERS       {n_layers}",
        f"#define VIT_SEQ_LEN        197",
        f"#define VIT_DIM            192",
        f"#define VIT_N_HEADS        3",
        f"#define VIT_HEAD_DIM       64",
        f"#define VIT_FFN_DIM        768",
        f"#define VIT_N_CLASSES      1000",
        "",
        "// Patch embedding requantizer (per-channel, VIT_DIM entries)",
        f"static const int32_t PATCH_MULT[{len(pm_pc)}]  = {{{', '.join(str(int(v)) for v in pm_pc)}}};",
        f"static const int32_t PATCH_SHIFT[{len(ps_pc)}] = {{{', '.join(str(int(v)) for v in ps_pc)}}};",
        "",
        "// Per-layer, per-channel requantizer params",
        c_arr_pc("PROJ", proj_keys, 0),
        c_arr_pc("PROJ", proj_keys, 1),
        c_arr_pc("OPROJ", oproj_keys, 0),
        c_arr_pc("OPROJ", oproj_keys, 1),
        c_arr_pc("FFN_GATE", fc1_keys, 0),
        c_arr_pc("FFN_GATE", fc1_keys, 1),
        c_arr_pc("FFN_DOWN", fc2_keys, 0),
        c_arr_pc("FFN_DOWN", fc2_keys, 1),
        "",
        "// Score/attn stay scalar per-layer (token-pair axis, not channel)",
        arr_scalar("SCORE", score_keys),
        arr_shift_scalar("SCORE", score_keys),
        arr_scalar("ATTN", attn_keys),
        arr_shift_scalar("ATTN", attn_keys),
        "",
        "// Float scale_y per OUTPUT CHANNEL (value represented by one int8",
        "// unit) -- used by software bias-add on the RISC-V core (dequant ->",
        "// add -> requant around the XBOX HW matmul).",
    ]

    lines.append(f"static const float OP_SCALE_PATCH_EMBED[{len(op_scales['patch_embed'])}] = "
                f"{{{', '.join(f'{v:.8e}f' for v in op_scales['patch_embed'])}}};")
    lines.append(c_farr_pc("OP_SCALE_PROJ",  proj_keys,  op_scales))
    lines.append(c_farr_pc("OP_SCALE_OPROJ", oproj_keys, op_scales))
    lines.append(c_farr_pc("OP_SCALE_FC1",   fc1_keys,   op_scales))
    lines.append(c_farr_pc("OP_SCALE_FC2",   fc2_keys,   op_scales))
    lines.append("")
    lines.append("// ln1/ln2 stay scalar (their only consumer is a channel-contracting")
    lines.append("// matmul, same reasoning as SCORE/ATTN); final_norm is per-channel")
    lines.append("// (its consumer, the classification head, runs in float).")
    lines.append(f"static const float LN_SCALE_LN1[{n_layers}] = "
                f"{{{', '.join(f'{ln_scales[k]:.8e}f' for k in ln1_keys)}}};")
    lines.append(f"static const float LN_SCALE_LN2[{n_layers}] = "
                f"{{{', '.join(f'{ln_scales[k]:.8e}f' for k in ln2_keys)}}};")
    fn = ln_scales["final_norm"]
    lines.append(f"static const float LN_SCALE_FINAL_NORM[{len(fn)}] = {{{', '.join(f'{v:.8e}f' for v in fn)}}};")
    lines += [
        "",
        "#endif // SCALES_H",
    ]
    header_path = os.path.join(out_dir, "scales.h")
    with open(header_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\n[calibrate] Wrote {header_path}")

    # Also emit a Python version for use in forward_int8 / unit tests.
    # Per-channel values are stored as plain lists (np.ndarray isn't
    # eval-friendly in a generated module) -- vit_tiny.py wraps them in
    # np.asarray() on load.
    def _pylist(v):
        return [int(x) for x in v] if np.asarray(v).dtype.kind in "iu" else [float(x) for x in v]

    py_path = os.path.join(out_dir, "scales.py")
    with open(py_path, "w", encoding="utf-8") as f:
        f.write("# AUTO-GENERATED by calibrate_vit_tiny.py -- DO NOT EDIT\n")
        f.write("# PROJ/OPROJ/FFN_GATE/FFN_DOWN/PATCH/SCORE/ATTN: (mult, shift) pairs, each\n")
        f.write("# either per-layer-scalar (score/attn) or per-layer-per-channel (the rest).\n")
        f.write("SCALES = {\n")
        for k, (m, s) in scales.items():
            if np.ndim(m) == 0:
                f.write(f"    {k!r}: ({int(m)}, {int(s)}),\n")
            else:
                f.write(f"    {k!r}: ({_pylist(m)!r}, {_pylist(s)!r}),\n")
        f.write("}\n\n")
        f.write("# Float scale_y per requantizer point -- per-channel list (or scalar for\n")
        f.write("# score/attn, which have none) -- for software bias-add\n")
        f.write("OP_SCALES = {\n")
        for k, v in op_scales.items():
            if np.ndim(v) == 0:
                f.write(f"    {k!r}: {float(v)!r},\n")
            else:
                f.write(f"    {k!r}: {_pylist(v)!r},\n")
        f.write("}\n\n")
        f.write("# Float scale for each software-LayerNorm's requantized output -- scalar\n")
        f.write("# for ln1/ln2 (feed a channel-contracting matmul), per-channel list for\n")
        f.write("# final_norm (feeds the float classification head).\n")
        f.write("LN_SCALES = {\n")
        for k, v in ln_scales.items():
            if np.ndim(v) == 0:
                f.write(f"    {k!r}: {float(v)!r},\n")
            else:
                f.write(f"    {k!r}: {_pylist(v)!r},\n")
        f.write("}\n")
    print(f"[calibrate] Wrote {py_path}")


# ── Entry point ───────────────────────────────────────────────────────────────

def fix_pos_embed_cls_scale(patch_scale) -> None:
    """Requantize weights_int8/{pos_embed,cls_token}.npy to `patch_scale`
    (now a per-channel (VIT_DIM,) array, broadcasting correctly over both
    pos_embed's (seq_len, dim) and cls_token's (dim,) shape) -- the SAME
    per-channel scale export_vit_tiny.py's VitTinyWeights.quantize() used for
    the patch-embed matmul output (x_p) -- overwriting the export-time
    versions, which were each quantized with their OWN independent
    max(|w|)/127 scale instead.

    Why this matters: forward_int8() (and the firmware's tr_add() step)
    computes `x = patch_output_int8 + pos_embed_int8` (then + cls_token) as
    a RAW INT8 ADD, with no dequant/requant around it (unlike every other
    bias-add in the model, which goes through _add_bias_int8's
    dequant->add->requant). Adding two int8 codes directly is only a valid
    quantized addition when both operands share the same scale. Before this
    fix they didn't: pos_embed/cls_token's own scale was ~1.6x patch_scale
    (confirmed on this checkpoint), so every CLS/pos-embed add was
    combining physically-mismatched quantities regardless of whether the
    add itself saturated or wrapped -- a correctness bug independent of,
    and a more fundamental problem than, the int8-wraparound bug fixed
    earlier in forward_int8() (commit fixing x_p + pos_int8 -> saturating_add).

    Must run AFTER calibration determines patch_scale (export_vit_tiny.py
    quantizes pos_embed/cls_token before that scale exists at all -- this
    is a necessary second pass, not something export could have done
    itself in one step).
    """
    for name in ("pos_embed", "cls_token"):
        w = np.load(os.path.join(W_DIR, "weights_float", f"{name}.npy"))
        q = np.clip(np.round(w / patch_scale), -127, 127).astype(np.int8)
        out_path = os.path.join(W_DIR, "weights_int8", f"{name}.npy")
        np.save(out_path, q)
        ps = np.asarray(patch_scale)
        print(f"[calibrate] rescaled {name}: own-scale -> patch_scale (per-channel) "
              f"range=[{ps.min():.3e}..{ps.max():.3e}] (wrote {out_path})")


def main():
    parser = argparse.ArgumentParser(description="Calibrate ViT-Tiny INT8 scales")
    parser.add_argument("--n-calib", type=int, default=64,
                        help="Number of random calibration images (default: 64)")
    parser.add_argument("--images-dir", type=str, default=None,
                        help="Calibrate on real photos from this folder instead of "
                             "synthetic uniform random noise — see calibrate()")
    args = parser.parse_args()

    scales, op_scales, ln_scales = calibrate(
        n_calib=args.n_calib,
        images_dir=args.images_dir)
    emit_header(scales, op_scales, ln_scales)
    fix_pos_embed_cls_scale(op_scales['patch_embed'])


if __name__ == "__main__":
    main()
