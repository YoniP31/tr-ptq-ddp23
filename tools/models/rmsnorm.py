"""
models/rmsnorm.py — Bit-accurate hardware VPU RMSNorm.

Delegates to the compiled C++ model (infra/tr_math_hw.py ->
src/ips/tr_ptq/emulation/tr_math_model.hpp), the same code RTL-verified via
verify_block.py rmsnorm (against tr_soc_top_int, CMD=0x03). This used to be a
hand-ported Python reimplementation of the RTL; that duplication is exactly
what let gelu_int8 (a sibling hand-port) silently drift from real hardware —
see docs/platform/known_issues.md. There is now exactly one implementation.

The VPU executes a 4-pass fixed-point sequence (RM_P1..RM_P4 in
tr_soc_ctrl_int.sv), only numerically meaningful when Σx² > ~3000 (average
|x[i]| ≳ 20 for N=8 elements) — see docs/platform/known_issues.md.
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from infra.tr_math_hw import (  # noqa: F401  (re-exported for callers)
    rmsnorm_hw,
    rmsnorm_ln_pass as _tr_ln_alu,
    rmsnorm_exp_pass as _tr_exp_backbone,
)
