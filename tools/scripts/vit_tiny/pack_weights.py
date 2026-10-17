#!/usr/bin/env python3
"""
scripts/vit_tiny/pack_weights.py — Pack ViT-Tiny INT8 weights into a flat DDR binary.

Run AFTER export_vit_tiny.py has populated tools/data/vit_tiny/weights_int8/.

Outputs:
  tools/data/vit_tiny/weights.bin      — flat INT8 binary (DDR image)
  tools/data/weight_layout.h           — C header with DDR byte offsets

DDR layout (all tensors start at 16-byte-aligned offsets; all sizes happen to
be multiples of 16 bytes given dim=192, ffn_dim=768, seq_len=197):

  Offset 0             : cls_token   (192 B)
  Offset 192           : pos_embed   (197 × 192 = 37 824 B)
  Offset 38 016        : W_patch     (192 × 768 = 147 456 B)
  Offset 185 472       : W_head      (1000 × 192 = 192 000 B)
  Offset 377 472       : layer 0     W_Q  (192×192=36 864 B)
                                     W_K  (36 864 B)
                                     W_V  (36 864 B)
                                     W_O  (36 864 B)
                                     W_gate (768×192=147 456 B)
                                     W_down (192×768=147 456 B)
                                     → 442 368 B per layer
  Offset 377 472 + i*442 368 : layer i  (same order)
  ...
  Total: 377 472 + 12 × 442 368 = 5 685 888 B ≈ 5.4 MB
"""

import os, sys
import numpy as np

ROOT      = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
INT8_DIR  = os.path.join(ROOT, "tools", "data", "vit_tiny", "weights_int8")
FLOAT_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny", "weights_float")
OUT_BIN   = os.path.join(ROOT, "tools", "data", "vit_tiny", "weights.bin")
OUT_H     = os.path.join(ROOT, "tools", "data", "weight_layout.h")

N_LAYERS  = 12
DIM       = 192
FFN_DIM   = 768
SEQ_LEN   = 197     # 196 patches + 1 CLS
N_CLASSES = 1000
PATCH_DIM = 768     # 16×16×3


def _align16(offset: int) -> int:
    """Round offset up to the next 16-byte boundary."""
    return (offset + 15) & ~15


def _load(name: str) -> np.ndarray:
    path = os.path.join(INT8_DIR, f"{name}.npy")
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"Missing: {path}\n"
            "Run tools/scripts/vit_tiny/export_vit_tiny.py first."
        )
    arr = np.load(path)
    assert arr.dtype == np.int8, f"{name} dtype {arr.dtype} ≠ int8"
    return arr


def _load_float(name: str) -> np.ndarray:
    """Load a float32 weight (LayerNorm affine params / biases) -- these are
    NOT quantized (computed in software on the RISC-V core, not the XBOX HW
    matmul sequencer -- see tools/models/vit_tiny.py's forward_int8)."""
    path = os.path.join(FLOAT_DIR, f"{name}.npy")
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"Missing: {path}\n"
            "Run tools/scripts/vit_tiny/export_vit_tiny.py first."
        )
    arr = np.load(path).astype(np.float32)
    return arr


def pack() -> None:
    os.makedirs(os.path.dirname(OUT_H), exist_ok=True)

    layout = {}   # name → (offset, size_bytes)
    chunks = []   # list of (offset, bytes_object)
    cursor = 0

    def emit(name: str, data: np.ndarray) -> None:
        nonlocal cursor
        cursor = _align16(cursor)
        raw = data.tobytes()
        layout[name] = (cursor, len(raw))
        chunks.append((cursor, raw))
        cursor += len(raw)
        print(f"  {name:30s}  offset={cursor - len(raw):>10d}  size={len(raw):>10d} B")

    print("[pack_weights] Loading and packing:")

    # ── Non-layer tensors ───────────────────────────────────────────────────
    emit("cls_token",  _load("cls_token").reshape(-1))  # (192,)
    emit("pos_embed",  _load("pos_embed"))               # (197, 192)
    emit("W_patch",    _load("patch_W"))                 # (192, 768)
    emit("W_head",     _load("head_W"))                  # (1000, 192)

    # Final LayerNorm affine params + patch-embed bias -- float32, computed in
    # software (RISC-V core), not the XBOX HW sequencer. See docs/platform/known_issues.md.
    emit("norm_weight", _load_float("norm_weight"))      # (192,) f32
    emit("norm_bias",   _load_float("norm_bias"))        # (192,) f32
    emit("patch_b",     _load_float("patch_b"))          # (192,) f32

    # ── Per-layer tensors ───────────────────────────────────────────────────
    layer_base = _align16(cursor)
    for i in range(N_LAYERS):
        emit(f"W_Q_{i}",    _load(f"layer_{i}_W_Q"))    # (192, 192)
        emit(f"W_K_{i}",    _load(f"layer_{i}_W_K"))
        emit(f"W_V_{i}",    _load(f"layer_{i}_W_V"))
        emit(f"W_O_{i}",    _load(f"layer_{i}_W_O"))
        emit(f"W_gate_{i}", _load(f"layer_{i}_W_gate")) # (768, 192)
        emit(f"W_down_{i}", _load(f"layer_{i}_W_down")) # (192, 768)

        # Per-block LayerNorm affine params + linear biases -- float32,
        # computed in software (RISC-V core). See docs/platform/known_issues.md.
        emit(f"norm1_w_{i}", _load_float(f"layer_{i}_norm1_weight"))  # (192,) f32
        emit(f"norm1_b_{i}", _load_float(f"layer_{i}_norm1_bias"))    # (192,) f32
        emit(f"norm2_w_{i}", _load_float(f"layer_{i}_norm2_weight"))  # (192,) f32
        emit(f"norm2_b_{i}", _load_float(f"layer_{i}_norm2_bias"))    # (192,) f32
        emit(f"b_Q_{i}",    _load_float(f"layer_{i}_b_Q"))    # (192,) f32
        emit(f"b_K_{i}",    _load_float(f"layer_{i}_b_K"))    # (192,) f32
        emit(f"b_V_{i}",    _load_float(f"layer_{i}_b_V"))    # (192,) f32
        emit(f"b_O_{i}",    _load_float(f"layer_{i}_b_O"))    # (192,) f32
        emit(f"b_gate_{i}", _load_float(f"layer_{i}_b_gate")) # (768,) f32
        emit(f"b_down_{i}", _load_float(f"layer_{i}_b_down")) # (192,) f32

    total = _align16(cursor)
    print(f"[pack_weights] Total: {total} B ({total/1e6:.2f} MB)")

    # ── Write binary ────────────────────────────────────────────────────────
    blob = bytearray(total)
    for offset, raw in chunks:
        blob[offset:offset + len(raw)] = raw
    with open(OUT_BIN, "wb") as f:
        f.write(blob)
    print(f"[pack_weights] Wrote binary → {OUT_BIN}")

    # ── Write C header ──────────────────────────────────────────────────────
    per_layer = layout["W_Q_1"][0] - layout["W_Q_0"][0]  # stride between layers

    lines = [
        "// AUTO-GENERATED by pack_weights.py -- DO NOT EDIT",
        "#ifndef WEIGHT_LAYOUT_H",
        "#define WEIGHT_LAYOUT_H",
        "#include <stdint.h>",
        "",
        "// Set DDR_WEIGHT_BASE to the DDR physical address where weights.bin is loaded.",
        "// In simulation: firmware loads weights.bin at address 0; set base = 0.",
        "// On FPGA: set to the actual DDR start address used by the boot loader.",
        "#ifndef DDR_WEIGHT_BASE",
        "#define DDR_WEIGHT_BASE  0x00000000u",
        "#endif",
        "",
        f"#define VIT_WEIGHT_TOTAL_BYTES  {total}u",
        "",
        "// -- Non-layer tensors --------------------------------------------------",
    ]

    for name in ["cls_token", "pos_embed", "W_patch", "W_head"]:
        off, sz = layout[name]
        up = name.upper()
        lines.append(f"#define DDR_OFF_{up}  {off}u")
        lines.append(f"#define DDR_{up}   ((const int8_t *)(DDR_WEIGHT_BASE + DDR_OFF_{up}))")
        lines.append(f"#define DDR_BYTES_{up}  {sz}u")
        lines.append("")

    lines.append("// Final LayerNorm affine params + patch-embed bias -- float32")
    for name in ["norm_weight", "norm_bias", "patch_b"]:
        off, sz = layout[name]
        up = name.upper()
        lines.append(f"#define DDR_ADDR_{up}  (DDR_WEIGHT_BASE + {off}u)  /* {sz} B f32 */")
    lines.append("")

    lines += [
        "// -- Per-layer tensors (stride between consecutive layers) --------------",
        f"#define DDR_LAYER_STRIDE  {per_layer}u",
        f"#define DDR_LAYER0_BASE   {layout['W_Q_0'][0]}u",
        "",
        "// Byte offset of each tensor within a layer block",
    ]

    off0 = layout["W_Q_0"][0]
    for tag in ["W_Q", "W_K", "W_V", "W_O", "W_gate", "W_down",
                "norm1_w", "norm1_b", "norm2_w", "norm2_b",
                "b_Q", "b_K", "b_V", "b_O", "b_gate", "b_down"]:
        rel = layout[f"{tag}_0"][0] - off0
        sz  = layout[f"{tag}_0"][1]
        lines.append(f"#define DDR_REL_{tag.upper()}  {rel}u  /* {sz} B */")

    lines += [
        "",
        "// Per-layer DDR base address and per-tensor pointer macros",
        "#define DDR_LAYER_BASE(i)  (DDR_WEIGHT_BASE + DDR_LAYER0_BASE + (uint32_t)(i) * DDR_LAYER_STRIDE)",
        "#define DDR_W_Q(i)    ((const int8_t *)(DDR_LAYER_BASE(i) + DDR_REL_W_Q))",
        "#define DDR_W_K(i)    ((const int8_t *)(DDR_LAYER_BASE(i) + DDR_REL_W_K))",
        "#define DDR_W_V(i)    ((const int8_t *)(DDR_LAYER_BASE(i) + DDR_REL_W_V))",
        "#define DDR_W_O(i)    ((const int8_t *)(DDR_LAYER_BASE(i) + DDR_REL_W_O))",
        "#define DDR_W_GATE(i) ((const int8_t *)(DDR_LAYER_BASE(i) + DDR_REL_W_GATE))",
        "#define DDR_W_DOWN(i) ((const int8_t *)(DDR_LAYER_BASE(i) + DDR_REL_W_DOWN))",
        "",
        "// DDR address macros (uint32_t, for load_from_ddr / tr_*_ddr functions)",
        "#define DDR_ADDR_W_Q(i)    (DDR_LAYER_BASE(i) + DDR_REL_W_Q)",
        "#define DDR_ADDR_W_K(i)    (DDR_LAYER_BASE(i) + DDR_REL_W_K)",
        "#define DDR_ADDR_W_V(i)    (DDR_LAYER_BASE(i) + DDR_REL_W_V)",
        "#define DDR_ADDR_W_O(i)    (DDR_LAYER_BASE(i) + DDR_REL_W_O)",
        "#define DDR_ADDR_W_GATE(i) (DDR_LAYER_BASE(i) + DDR_REL_W_GATE)",
        "#define DDR_ADDR_W_DOWN(i) (DDR_LAYER_BASE(i) + DDR_REL_W_DOWN)",
        "",
        "// Per-block LayerNorm affine params + linear biases -- float32,",
        "// computed in software (RISC-V core), not the XBOX HW sequencer.",
        "#define DDR_ADDR_NORM1_W(i)  (DDR_LAYER_BASE(i) + DDR_REL_NORM1_W)",
        "#define DDR_ADDR_NORM1_B(i)  (DDR_LAYER_BASE(i) + DDR_REL_NORM1_B)",
        "#define DDR_ADDR_NORM2_W(i)  (DDR_LAYER_BASE(i) + DDR_REL_NORM2_W)",
        "#define DDR_ADDR_NORM2_B(i)  (DDR_LAYER_BASE(i) + DDR_REL_NORM2_B)",
        "#define DDR_ADDR_B_Q(i)      (DDR_LAYER_BASE(i) + DDR_REL_B_Q)",
        "#define DDR_ADDR_B_K(i)      (DDR_LAYER_BASE(i) + DDR_REL_B_K)",
        "#define DDR_ADDR_B_V(i)      (DDR_LAYER_BASE(i) + DDR_REL_B_V)",
        "#define DDR_ADDR_B_O(i)      (DDR_LAYER_BASE(i) + DDR_REL_B_O)",
        "#define DDR_ADDR_B_GATE(i)   (DDR_LAYER_BASE(i) + DDR_REL_B_GATE)",
        "#define DDR_ADDR_B_DOWN(i)   (DDR_LAYER_BASE(i) + DDR_REL_B_DOWN)",
        "#define DDR_ADDR_W_PATCH   (DDR_WEIGHT_BASE + DDR_OFF_W_PATCH)",
        "#define DDR_ADDR_W_HEAD    (DDR_WEIGHT_BASE + DDR_OFF_W_HEAD)",
        "#define DDR_ADDR_POS_EMBED (DDR_WEIGHT_BASE + DDR_OFF_POS_EMBED)",
        "#define DDR_ADDR_CLS_TOKEN (DDR_WEIGHT_BASE + DDR_OFF_CLS_TOKEN)",
        "",
        "#endif // WEIGHT_LAYOUT_H",
    ]

    with open(OUT_H, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"[pack_weights] Wrote header  -> {OUT_H}")


if __name__ == "__main__":
    pack()
