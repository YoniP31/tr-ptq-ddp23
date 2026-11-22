#!/usr/bin/env python3
"""Generate test data for apps/llama_softmax_test from the golden package.

Takes N_TILES evenly spaced real Llama attention tiles (8 int8 scores in Q4.4) from
tools/data/llama32_1b/golden/golden_vectors.npz (tools/scripts/llama32_1b/export_golden.py) with their bit-exact probabilities
(uint8, Q0.8) and tile offsets z (int8). The simulation image loads at most 24 KB of initialized data, hence the subset.

Usage: python3 tools/scripts/testgen/gen_llama_softmax.py
Output: src/ips/pulpenix_sw/apps/llama_softmax_test/weights.h
"""
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from infra.emit import c_array, c_define, write_header  # noqa: E402

GOLDEN = os.path.join(ROOT, "tools", "data", "llama32_1b", "golden", "golden_vectors.npz")
OUT = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "llama_softmax_test", "weights.h")
N_TILES = 900


def main():
    d = np.load(GOLDEN, allow_pickle=True)
    idx = np.linspace(0, len(d["sm_tiles"]) - 1, N_TILES).astype(int)
    x, p, z = d["sm_tiles"][idx].astype(np.int8), d["sm_probs"][idx].astype(np.uint8), d["sm_z"][idx].astype(np.int8)
    write_header(OUT, sections=["// -- Dimensions", c_define("SM_TILES", N_TILES), "// -- Tiles and expected output",
                                "\n".join([c_array("sm_x", x), c_array("sm_p_exp", p, "uint8_t"), c_array("sm_z_exp", z)])],
                 guard="LLAMA_SOFTMAX_WEIGHTS_H")
    print(f"{N_TILES} tiles -> {OUT}")


if __name__ == "__main__":
    main()
