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

Algorithm (roadmap §5c / §8.10):
  1. Load timm pretrained model; register PyTorch hooks on all Linear layers.
  2. Run N_CALIB synthetic random images through the model.
  3. For each linear layer, record the float input, weight, and output tensors.
  4. For each requantizer point:
       scale_W  = max(|W|) / 127           (weight quantization scale)
       scale_x  = percentile_99(|x|) / 127 (input activation quantization scale)
       max_float_acc = percentile_99(|y|)   (float matmul output magnitude)
       max_int32_acc = max_float_acc / (scale_W * scale_x)
       shift = ceil(log2(max_int32_acc / 127))
       mult  = round(127 * 2^shift / max_int32_acc)
  5. For attention scores: reconstruct Q, K from fused QKV hook data; compute
     all pairwise dot products; derive score_mult/score_shift.
     For attention output: compute softmax(scores) @ V_float; derive attn_mult/attn_shift.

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


def derive_requant_typical(median_int32: float, target_median_abs: float) -> tuple[int, int]:
    """
    Derive (mult, shift) so the MEDIAN accumulator value maps to
    ~target_median_abs, instead of derive_requant()'s "P99.9 maps to 127".

    Why: derive_requant() is tail-safe (it sizes the scale so the rare P99.9
    outlier just avoids clipping), which is correct for ops that feed a matmul
    (proj, ffn_gate) — but for ops whose output is written into the residual
    stream x (patch embed, O-proj, FFN-down), a tail-safe scale leaves the
    TYPICAL value tiny, and x directly feeds the hardware RMSNorm, which
    collapses to ~0 below Σx² ≈ 3000 per 8-group (tools/models/rmsnorm.py).
    Measured: with pure tail-safe scaling, 55-95% of early-layer RMSNorm groups
    fell below that floor (docs/known_issues.md).

    Implementation: derive_requant(M) sizes the scale as 127/M. Solving
    127/M' = target_median_abs/median_int32 for M' lets us reuse it directly
    (same headroom/overflow-guard logic), targeting the median instead of max.
    Deliberately trades tail saturation for keeping the typical magnitude in
    RMSNorm's valid range.
    """
    if median_int32 < 1e-9:
        return 1, 0
    virtual_max = median_int32 * (127.0 / target_median_abs)
    return derive_requant(virtual_max)


# ── Calibration ───────────────────────────────────────────────────────────────

def calibrate(n_calib: int = 64, residual_target_median: float = 24.0,
             residual_target_percentile: float = 15.0) -> dict:
    """
    Run n_calib random images through the timm model; derive per-layer scales.

    residual_target_median: target |value| for ops writing into the residual
        stream (patch embed, O-proj, FFN-down) — see derive_requant_typical().
        ~24 keeps per-8-group Σx² comfortably above the hardware RMSNorm's
        ~3000 valid-range floor (8 * 24^2 ≈ 4600) while still allowing outlier
        channels to saturate.
    residual_target_percentile: which percentile of |y| gets mapped to
        residual_target_median. Originally hardcoded to the median (p=50) --
        but targeting the median guarantees, by definition, that ~half of all
        groups fall BELOW the target and therefore below RMSNorm's floor.
        Measured with p=50: 62-88% collapse in the earliest layers
        (eval_calibration.py). Targeting a lower percentile instead (more of
        the distribution's mass placed above the target) trades away some
        headroom for large channels in exchange for far fewer groups
        collapsing to zero. Tune with eval_calibration.py's per-layer
        collapse-fraction report if it's still too high (lower this further)
        or top-1 agreement regresses from over-saturation (raise it back
        toward 50).
    Returns a dict mapping scale-name → (mult, shift).
    """
    RESIDUAL_TARGET_MEDIAN     = residual_target_median
    RESIDUAL_TARGET_PERCENTILE = residual_target_percentile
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

    # ── Run calibration images ────────────────────────────────────────────────
    data_cfg   = timm.data.resolve_model_data_config(model)
    transforms = timm.data.create_transform(**data_cfg, is_training=False)
    from PIL import Image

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

    def process_linear(key_out: str, hook_key: str, split: Optional[str] = None,
                       residual: bool = False) -> None:
        """
        Compute (mult, shift) for one requantizer point from hook data.
        split: if set ('Q','K','V'), take that third of the fused QKV weight/output.
        residual: this op's output is written into the residual stream x (feeds
            the next hardware RMSNorm) — use derive_requant_typical (median-
            targeted) instead of derive_requant (P99.9-targeted). See
            derive_requant_typical's docstring.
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

        scale_W  = float(np.max(np.abs(w))) / 127.0
        max_x    = _percentile_max(x_s)
        scale_x  = max_x / 127.0
        max_y    = _percentile_max(y_s)

        if scale_W * scale_x < 1e-12:
            scales[key_out] = (1, 0)
            return

        max_int32 = max_y / (scale_W * scale_x)
        if residual:
            target_y      = _percentile_max(y_s, p=RESIDUAL_TARGET_PERCENTILE)
            target_int32  = target_y / (scale_W * scale_x)
            scales[key_out] = derive_requant_typical(target_int32, RESIDUAL_TARGET_MEDIAN)
            print(f"  {key_out:30s}: p{RESIDUAL_TARGET_PERCENTILE:.0f}_y={target_y:.3f}  "
                  f"p{RESIDUAL_TARGET_PERCENTILE:.0f}_acc={target_int32:.1f}  "
                  f"[residual→p{RESIDUAL_TARGET_PERCENTILE:.0f}={RESIDUAL_TARGET_MEDIAN}]  "
                  f"→ mult={scales[key_out][0]}  shift={scales[key_out][1]}")
        else:
            scales[key_out] = derive_requant(max_int32)
            print(f"  {key_out:30s}: max_y={max_y:.3f}  max_acc={max_int32:.1f}  "
                  f"→ mult={scales[key_out][0]}  shift={scales[key_out][1]}")

    # Patch embedding — writes the initial residual stream, so target the
    # median (see process_linear's `residual` docstring).
    print("[calibrate] Patch embedding:")
    process_linear("patch_embed", "patch_embed", residual=True)

    # Per-layer linear scales
    print("[calibrate] Per-layer scales:")
    for i in range(12):
        print(f"  --- Layer {i} ---")
        # Q/K/V share the fused weight; use unified scale for proj (all 3)
        process_linear(f"L{i}_proj", f"L{i}_qkv")     # unified proj scale

        # Attention scores: Q_float @ K_float dot products
        _derive_score_scales(i, hook_data, n_heads, head_dim, scales)

        # Attention output: softmax(scores_float) @ V_float
        _derive_attn_scales(i, hook_data, n_heads, head_dim, seq_len, scales)

        # Output projection and FFN-down write the residual stream → median-
        # targeted. FFN gate feeds GELU (not the residual) → tail-safe as before.
        process_linear(f"L{i}_oproj",   f"L{i}_oproj",  residual=True)
        process_linear(f"L{i}_fc1",     f"L{i}_fc1")     # ffn_gate (pre-GELU)
        process_linear(f"L{i}_fc2",     f"L{i}_fc2",     residual=True)  # ffn_down

    return scales


def _derive_score_scales(i: int, hook_data: dict, n_heads: int,
                         head_dim: int, scales: dict) -> None:
    """
    Derive score_mult/score_shift for layer i from captured QKV float outputs.

    After the proj requantizer Q_int8 and K_int8 both span [-127, 127] at their
    respective max-abs calibration values (max_Q_float and max_K_float).
    The INT32 score accumulator is:
        score_int32 = dot(Q_int8[s], K_int8[t])
                   ≈ score_float * 127^2 / (max_Q_float * max_K_float)
    """
    data = hook_data[f"L{i}_qkv"]
    dim  = data[0]["w"].shape[0] // 3

    # Float max abs values of Q and K outputs (each shape (B, seq, dim))
    max_Q = _percentile_max([d["y"][..., :dim]   for d in data])
    max_K = _percentile_max([d["y"][..., dim:2*dim] for d in data])

    score_maxes = []
    for d in data:
        y = d["y"]                              # (B, seq, 576)
        B, N, _ = y.shape
        qkv = y.reshape(B, N, 3, n_heads, head_dim)
        Q_t = qkv[:, :, 0].transpose(0, 2, 1, 3)  # (B, n_heads, N, head_dim)
        K_t = qkv[:, :, 1].transpose(0, 2, 1, 3)
        scores = Q_t @ K_t.transpose(0, 1, 3, 2)   # (B, n_heads, N, N)
        score_maxes.append(float(np.percentile(np.abs(scores), 99.9)))

    max_float_score = max(score_maxes)
    # score_int32 = score_float / (scale_Q * scale_K)
    # where scale_Q = max_Q / 127, scale_K = max_K / 127
    max_int32_score = max_float_score * (127.0 ** 2) / (max_Q * max_K)

    scales[f"L{i}_score"] = derive_requant(max_int32_score)
    print(f"  {'L'+str(i)+'_score':30s}: max_score_f={max_float_score:.3f}  "
          f"max_acc={max_int32_score:.1f}  "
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

def emit_header(scales: dict, n_layers: int = 12) -> None:
    """Write tools/data/scales.h and tools/data/scales.py."""
    out_dir = os.path.join(ROOT, "tools", "data")
    os.makedirs(out_dir, exist_ok=True)

    def arr(name: str, keys: list) -> str:
        vals = ", ".join(str(scales[k][0]) for k in keys)
        return f"static const int32_t LAYER_{name}_MULT[{n_layers}]  = {{{vals}}};"

    def arr_shift(name: str, keys: list) -> str:
        vals = ", ".join(str(scales[k][1]) for k in keys)
        return f"static const int32_t LAYER_{name}_SHIFT[{n_layers}] = {{{vals}}};"

    proj_keys      = [f"L{i}_proj"  for i in range(n_layers)]
    score_keys     = [f"L{i}_score" for i in range(n_layers)]
    attn_keys      = [f"L{i}_attn"  for i in range(n_layers)]
    oproj_keys     = [f"L{i}_oproj" for i in range(n_layers)]
    fc1_keys       = [f"L{i}_fc1"   for i in range(n_layers)]
    fc2_keys       = [f"L{i}_fc2"   for i in range(n_layers)]

    pm, ps = scales["patch_embed"]
    lines = [
        "// AUTO-GENERATED by calibrate_vit_tiny.py -- DO NOT EDIT",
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
        "// Patch embedding requantizer",
        f"#define PATCH_MULT         {pm}",
        f"#define PATCH_SHIFT        {ps}",
        "",
        "// Per-layer requantizer params (index = layer 0..11)",
        arr("PROJ",      proj_keys),
        arr_shift("PROJ",      proj_keys),
        arr("SCORE",     score_keys),
        arr_shift("SCORE",     score_keys),
        arr("ATTN",      attn_keys),
        arr_shift("ATTN",      attn_keys),
        arr("OPROJ",     oproj_keys),
        arr_shift("OPROJ",     oproj_keys),
        arr("FFN_GATE",  fc1_keys),
        arr_shift("FFN_GATE",  fc1_keys),
        arr("FFN_DOWN",  fc2_keys),
        arr_shift("FFN_DOWN",  fc2_keys),
        "",
        "#endif // SCALES_H",
    ]
    header_path = os.path.join(out_dir, "scales.h")
    with open(header_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\n[calibrate] Wrote {header_path}")

    # Also emit a Python version for use in forward_int8 / unit tests
    py_path = os.path.join(out_dir, "scales.py")
    with open(py_path, "w", encoding="utf-8") as f:
        f.write("# AUTO-GENERATED by calibrate_vit_tiny.py -- DO NOT EDIT\n")
        f.write("SCALES = {\n")
        for k, (m, s) in scales.items():
            f.write(f"    {k!r}: ({m}, {s}),\n")
        f.write("}\n")
    print(f"[calibrate] Wrote {py_path}")


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Calibrate ViT-Tiny INT8 scales")
    parser.add_argument("--n-calib", type=int, default=64,
                        help="Number of random calibration images (default: 64)")
    parser.add_argument("--residual-target-median", type=float, default=24.0,
                        help="Target |value| for residual-writing ops "
                             "(patch embed, O-proj, FFN-down) — see calibrate()")
    parser.add_argument("--residual-target-percentile", type=float, default=15.0,
                        help="Which percentile of the float output gets mapped to "
                             "--residual-target-median (default 15; was hardcoded "
                             "to the median/p50, which guarantees ~half of all "
                             "RMSNorm groups fall below the valid-range floor) — "
                             "see calibrate()")
    args = parser.parse_args()

    scales = calibrate(n_calib=args.n_calib,
                       residual_target_median=args.residual_target_median,
                       residual_target_percentile=args.residual_target_percentile)
    emit_header(scales)


if __name__ == "__main__":
    main()
