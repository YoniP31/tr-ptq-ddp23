#!/usr/bin/env python3
"""
scripts/testgen/gen_flash_attn.py — Generate test data for flash_attn_test.

Usage: python3 tools/scripts/testgen/gen_flash_attn.py

Outputs:
  src/ips/pulpenix_sw/apps/flash_attn_test/weights.h

reference() is the single source of truth; compare.py imports it directly.
"""

import sys, os
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from infra.emit import c_array, c_define, write_header
from models.flash_attn import FlashAttnCfg, flash_attn_head, standard_attn_head


def reference():
    """
    Deterministic test data for flash_attn_test.
    Returns (Q, K, V_T, cfg, expected) where expected is the flash attention output.

    Config: seq_len=8, head_dim=8, values in [-8, 8].
    Scale factors chosen so dot products stay in INT8 range:
      score_shift=3  (max dot = 8*8*8=512, >>3 = 64)
      attn_shift=7   (max weighted sum = 8*127*8=8128, >>7 = 63)
    """
    cfg = FlashAttnCfg()
    rng = np.random.default_rng(seed=42)
    def r(shape):
        return np.clip(rng.integers(-8, 9, shape), -128, 127).astype(np.int8)

    Q   = r((cfg.seq_len, cfg.head_dim))
    K   = r((cfg.seq_len, cfg.head_dim))
    V_T = r((cfg.head_dim, cfg.seq_len))   # V transposed: (head_dim, seq_len)

    expected = flash_attn_head(Q, K, V_T, cfg)
    return Q, K, V_T, cfg, expected


if __name__ == "__main__":
    Q, K, V_T, cfg, expected = reference()

    # Cross-check against standard attention — print max diff for confidence
    std = standard_attn_head(Q, K, V_T, cfg)
    diff = np.abs(expected.astype(np.int32) - std.astype(np.int32))
    print(f"Flash vs standard: max_diff={diff.max()}  mean_diff={diff.mean():.2f}")
    if diff.max() > 2:
        print("  WARNING: diff > 2 — check quantisation parameters")

    print("Flash expected output:")
    for s in range(cfg.seq_len):
        vals = " ".join(f"{int(v):4d}" for v in expected[s])
        print(f"  tok {s}: {vals}")

    dims = "\n".join([
        c_define("FA_SEQ_LEN",    cfg.seq_len),
        c_define("FA_HEAD_DIM",   cfg.head_dim),
        c_define("FA_SCORE_MULT", cfg.score_mult),
        c_define("FA_SCORE_SHIFT",cfg.score_shift),
        c_define("FA_ATTN_MULT",  cfg.attn_mult),
        c_define("FA_ATTN_SHIFT", cfg.attn_shift),
    ])

    arrays = "\n".join([
        c_array("fa_Q",            Q),
        c_array("fa_K",            K),
        c_array("fa_V_T",          V_T),
        "// Tolerance +-1: flash and standard differ by at most 1-2 LSB.",
        c_array("fa_expected",     expected),
    ])

    header_path = os.path.join(
        ROOT, "src", "ips", "pulpenix_sw", "apps", "flash_attn_test", "weights.h"
    )
    os.makedirs(os.path.dirname(header_path), exist_ok=True)
    write_header(
        header_path,
        sections=["// -- Dimensions and scale factors", dims,
                  "// -- Test inputs and expected output", arrays],
        guard="FLASH_ATTN_WEIGHTS_H",
    )
    print(f"Wrote C header -> {header_path}")
