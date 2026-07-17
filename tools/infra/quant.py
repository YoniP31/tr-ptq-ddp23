"""
infra/quant.py — INT8 quantization primitives matching tr_tensor.c exactly.

quant() and gelu_int8() delegate to infra/tr_math_hw.py (the compiled,
RTL-verified hardware model) rather than hand-porting the math a second time —
that duplication is exactly what let the old gelu_int8 silently drift from
real hardware (wrong shape AND wrong fixed-point scale; see
docs/known_issues.md). softmax_row/saturating_add model the firmware's
CPU-side (not VPU-hardware) ops and stay hand-written here since there is no
separate hardware datapath for them to drift from.
"""

import math
import numpy as np
from infra.tr_math_hw import quant, gelu_hw as gelu_int8  # noqa: F401  (re-exported)

# ── EXP_LUT ──────────────────────────────────────────────────────────────────
# Matches _exp_lut[] in tr_tensor.c.
# EXP_LUT[k] = round(exp(-k) * 2^24).  Entries >= 18 are 0.
EXP_LUT = [round(math.exp(-i) * (1 << 24)) for i in range(256)]


def matmul_q(A, x, mult: int, shift: int) -> np.ndarray:
    """Mirrors tr_matmul(): INT32 accumulation + quant.  A:(R,C) x:(C,) → (R,) int8."""
    acc = np.asarray(A, np.int32) @ np.asarray(x, np.int32)
    return quant(acc, mult, shift)


def softmax_row(x) -> np.ndarray:
    """
    Mirrors tr_softmax_row(): Q24 LUT row-wise softmax.
    x:(n,) int8 → out:(n,) int8 in [0, 127].
    """
    x = np.asarray(x, np.int8)
    vmax = int(x.max())
    exps = np.array([EXP_LUT[int(vmax - int(v)) & 0xFF] for v in x], dtype=np.uint64)
    total = int(exps.sum())
    if total == 0:
        return np.zeros(len(x), dtype=np.int8)
    out = np.array([(int(e) * 127 + total // 2) // total for e in exps], np.int32)
    return np.clip(out, 0, 127).astype(np.int8)


def matmul_gelu_q(A, x, mult: int, shift: int) -> np.ndarray:
    """Mirrors tr_matmul_gelu(): INT32 matmul → requantize → VPU GELU."""
    return gelu_int8(quant(np.asarray(A, np.int32) @ np.asarray(x, np.int32), mult, shift))


def saturating_add(a, b) -> np.ndarray:
    """Mirrors tr_add(): element-wise INT8 saturating add."""
    return np.clip(np.asarray(a, np.int32) + np.asarray(b, np.int32), -128, 127).astype(np.int8)