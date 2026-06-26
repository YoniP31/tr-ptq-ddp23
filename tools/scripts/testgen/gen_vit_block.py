#!/usr/bin/env python3
"""
scripts/testgen/gen_vit_block.py — Generate weights.h for vit_block_test.

Usage: python3 tools/scripts/testgen/gen_vit_block.py

Outputs:
  src/ips/pulpenix_sw/apps/vit_block_test/weights.h

The reference() function is the single source of truth: compare.py imports and
calls it directly so there is no stale .npy risk.
"""

import sys, os
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from infra.emit  import c_array, c_define, write_header
from models.vit_block import VitBlockCfg, VitBlockWeights, forward

def reference():
    """
    Single source of truth for vit_block test data.
    Returns (x_in, weights, cfg, expected_output) — all deterministic.
    compare.py calls this directly instead of loading a .npy.

    Uses a single rng(42) sequentially for weights then x_in, matching the
    original gen_vit_block_weights.py behaviour that was known to pass compare.
    """
    cfg = VitBlockCfg()
    rng = np.random.default_rng(seed=42)
    def w(shape):
        return np.clip(rng.integers(-8, 9, shape), -128, 127).astype(np.int8)
    weights = VitBlockWeights(
        W_Q=w((cfg.dim, cfg.dim)),    W_K=w((cfg.dim, cfg.dim)),
        W_V=w((cfg.dim, cfg.dim)),    W_O=w((cfg.dim, cfg.dim)),
        W_gate=w((cfg.ffn_dim, cfg.dim)),
        W_down=w((cfg.dim, cfg.ffn_dim)),
    )
    x_in = np.clip(rng.integers(-64, 65, (cfg.seq_len, cfg.dim)), -128, 127).astype(np.int8)
    exp  = forward(x_in, weights, cfg)
    return x_in, weights, cfg, exp


if __name__ == "__main__":
    x_in, weights, cfg, expected = reference()

    dims = "\n".join([
        c_define("VIT_SEQ_LEN",    cfg.seq_len),
        c_define("VIT_DIM",        cfg.dim),
        c_define("VIT_N_HEADS",    cfg.n_heads),
        c_define("VIT_HEAD_DIM",   cfg.head_dim),
        c_define("VIT_FFN_DIM",    cfg.ffn_dim),
    ])

    scales = "\n".join([
        c_define("PROJ_MULT",      cfg.proj_mult),
        c_define("PROJ_SHIFT",     cfg.proj_shift),
        c_define("SCORE_MULT",     cfg.score_mult),
        c_define("SCORE_SHIFT",    cfg.score_shift),
        c_define("ATTN_MULT",      cfg.attn_mult),
        c_define("ATTN_SHIFT",     cfg.attn_shift),
        c_define("OPROJ_MULT",     cfg.oproj_mult),
        c_define("OPROJ_SHIFT",    cfg.oproj_shift),
        c_define("FFN_GATE_MULT",  cfg.ffn_gate_mult),
        c_define("FFN_GATE_SHIFT", cfg.ffn_gate_shift),
        c_define("FFN_DOWN_MULT",  cfg.ffn_down_mult),
        c_define("FFN_DOWN_SHIFT", cfg.ffn_down_shift),
    ])

    weight_arrays = "\n".join([
        c_array("W_Q",    weights.W_Q),
        c_array("W_K",    weights.W_K),
        c_array("W_V",    weights.W_V),
        c_array("W_O",    weights.W_O),
        c_array("W_gate", weights.W_gate),
        c_array("W_down", weights.W_down),
    ])

    test_data = "\n".join([
        c_array("x_in",           x_in),
        "// Tolerance +-4 LSB covers GELU approximation error.",
        c_array("expected_output", expected),
    ])

    header_path = os.path.join(
        ROOT, "src", "ips", "pulpenix_sw", "apps", "vit_block_test", "weights.h"
    )
    write_header(
        header_path,
        sections=["// -- Dimensions", dims,
                  "// -- Quantization scale factors", scales,
                  "// -- Weights", weight_arrays,
                  "// -- Test input + expected output", test_data],
        guard="WEIGHTS_H",
    )
    print(f"Wrote C header -> {header_path}")