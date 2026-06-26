#!/usr/bin/env python3
"""
scripts/testgen/gen_multi_block.py — Generate weights.h for multi_block_test (Phase 5a).

Usage: python3 tools/scripts/testgen/gen_multi_block.py

Outputs:
  src/ips/pulpenix_sw/apps/multi_block_test/weights.h

Generates N_LAYERS independent ViT encoder blocks, chains forward() calls,
and emits per-layer weight arrays + expected output for firmware verification.
Uses the same small config as vit_block_test (seq_len=4, dim=16) so the test
fits in SRAM without DDR weight streaming.
"""

import sys, os
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from infra.emit  import c_array, c_define, write_header
from models.vit_block import VitBlockCfg, VitBlockWeights, forward_stack

N_LAYERS = 2


def reference():
    """
    Single source of truth for multi_block test data.
    Returns (x_in, weights_list, cfg, expected_output).
    compare.py can import and call this directly.
    """
    cfg = VitBlockCfg()   # seq_len=4, dim=16, n_heads=2, ffn_dim=32
    rng = np.random.default_rng(seed=200)

    def w(shape):
        return np.clip(rng.integers(-8, 9, shape), -128, 127).astype(np.int8)

    weights_list = []
    for _ in range(N_LAYERS):
        weights_list.append(VitBlockWeights(
            W_Q=w((cfg.dim, cfg.dim)),    W_K=w((cfg.dim, cfg.dim)),
            W_V=w((cfg.dim, cfg.dim)),    W_O=w((cfg.dim, cfg.dim)),
            W_gate=w((cfg.ffn_dim, cfg.dim)),
            W_down=w((cfg.dim, cfg.ffn_dim)),
        ))

    x_in = np.clip(rng.integers(-64, 65, (cfg.seq_len, cfg.dim)),
                   -128, 127).astype(np.int8)

    print(f"[gen_multi_block] Running {N_LAYERS}-layer forward_stack...")
    expected = forward_stack(x_in, weights_list, cfg, rmsnorm_ssq_warn=True)
    print("[gen_multi_block] Done.")
    return x_in, weights_list, cfg, expected


if __name__ == "__main__":
    x_in, weights_list, cfg, expected = reference()

    dims = "\n".join([
        c_define("VIT_N_LAYERS",   N_LAYERS),
        c_define("VIT_SEQ_LEN",    cfg.seq_len),
        c_define("VIT_DIM",        cfg.dim),
        c_define("VIT_N_HEADS",    cfg.n_heads),
        c_define("VIT_HEAD_DIM",   cfg.head_dim),
        c_define("VIT_FFN_DIM",    cfg.ffn_dim),
    ])

    # All layers share the same quantization scales (same VitBlockCfg).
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

    weight_arrays = []
    for l, wt in enumerate(weights_list):
        weight_arrays += [
            c_array(f"W_Q_{l}",    wt.W_Q),
            c_array(f"W_K_{l}",    wt.W_K),
            c_array(f"W_V_{l}",    wt.W_V),
            c_array(f"W_O_{l}",    wt.W_O),
            c_array(f"W_gate_{l}", wt.W_gate),
            c_array(f"W_down_{l}", wt.W_down),
        ]

    test_data = "\n".join([
        c_array("x_in",           x_in),
        "// Tolerance +-4 LSB covers GELU approximation error.",
        c_array("expected_output", expected),
    ])

    out_dir = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "multi_block_test")
    os.makedirs(out_dir, exist_ok=True)
    header_path = os.path.join(out_dir, "weights.h")

    write_header(
        header_path,
        sections=[
            "// -- Dimensions",         dims,
            "// -- Quantization scales", scales,
            "// -- Per-layer weights",   "\n".join(weight_arrays),
            "// -- Test input + expected output", test_data,
        ],
        guard="WEIGHTS_H",
    )
    print(f"Wrote C header -> {header_path}")
