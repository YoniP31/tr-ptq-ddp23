#!/usr/bin/env python3
"""
scripts/testgen/gen_rmsnorm.py — Generate test data for rmsnorm_test.

Usage: python3 tools/scripts/testgen/gen_rmsnorm.py

Outputs:
  src/ips/pulpenix_sw/apps/rmsnorm_test/weights.h

reference() is the single source of truth; compare.py imports it directly.

Test vectors use |x[i]| ∈ [25, 100] so that Σx² > 3000, keeping
ctrl_scalar_sub_val negative and the backbone exp in its valid range.
Two independent groups of 8 are tested (N_GROUPS=2, total n=16).
"""

import sys, os
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from infra.emit import c_array, c_define, write_header
from models.rmsnorm import rmsnorm_hw, _tr_ln_alu, _tr_exp_backbone


N        = 8    # VPU width (hardcoded in hardware)
N_GROUPS = 2    # number of independent N=8 groups to test


def reference():
    """
    Deterministic test data for rmsnorm_test.
    Returns (x_in, expected) where expected = rmsnorm_hw applied group-wise.

    x_in    : (N_GROUPS*N,) INT8  — values with |x[i]| in [25, 100]
    expected: (N_GROUPS*N,) INT8  — hardware VPU output
    """
    rng = np.random.default_rng(seed=42)

    n_total = N_GROUPS * N
    # Generate values with magnitudes in [25, 100] (ensures Σx² > 5000 per group)
    magnitudes = rng.integers(25, 101, n_total).astype(np.int32)
    signs      = rng.choice([-1, 1], n_total)
    x_in       = np.clip(magnitudes * signs, -128, 127).astype(np.int8)

    # Apply rmsnorm_hw group-by-group (each group is one VPU call)
    expected = np.zeros(n_total, dtype=np.int8)
    for g in range(N_GROUPS):
        lo = g * N
        hi = lo + N
        expected[lo:hi] = rmsnorm_hw(x_in[lo:hi])

    return x_in, expected.reshape(N_GROUPS, N)


if __name__ == "__main__":
    x_in, expected = reference()

    n_total = N_GROUPS * N
    print(f"Test: {N_GROUPS} groups × {N} elements = {n_total} elements total\n")

    for g in range(N_GROUPS):
        lo, hi = g * N, g * N + N
        xg = x_in[lo:hi]
        S  = int(sum(int(xi) ** 2 for xi in xg))
        s_shifted = (S >> 4) & 0xFFFF
        log_s = _tr_ln_alu(s_shifted)
        reg_log = max(-128, min(127, -(log_s >> 1)))
        ctrl = max(-128, min(127, reg_log + 17))
        inv_rms = _tr_exp_backbone(ctrl)
        print(f"Group {g}: Σx²={S}  S>>4={s_shifted}  "
              f"log_s={log_s}  reg_log={reg_log}  ctrl={ctrl}  InvRMS={inv_rms}")
        xvals = " ".join(f"{int(v):4d}" for v in xg)
        evals = " ".join(f"{int(v):4d}" for v in expected[g])
        print(f"  x_in:    {xvals}")
        print(f"  expected:{evals}\n")

    dims = "\n".join([
        c_define("RMS_N",        N),
        c_define("RMS_N_GROUPS", N_GROUPS),
    ])

    arrays = "\n".join([
        c_array("rms_x_in",   x_in.reshape(N_GROUPS, N)),
        c_array("rms_expected", expected.reshape(N_GROUPS, N)),
    ])

    header_path = os.path.join(
        ROOT, "src", "ips", "pulpenix_sw", "apps", "rmsnorm_test", "weights.h"
    )
    os.makedirs(os.path.dirname(header_path), exist_ok=True)
    write_header(
        header_path,
        sections=["// -- Dimensions", dims,
                  "// -- Test inputs and expected output", arrays],
        guard="RMSNORM_WEIGHTS_H",
    )
    print(f"Wrote C header -> {header_path}")