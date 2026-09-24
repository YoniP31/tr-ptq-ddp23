#!/usr/bin/env python3
"""Post-RTL-parameterization error table for the 6 synthesized tr_nonlinear_vpu
formats (Q4.4, Q4.6, Q4.8, Q6.4, Q8.4, Q12.4), using the CONFIRMED as-shipped
constants (alpha 27/26/25/24 sixteenths, ln(sqrt(8))=17/16 rescaled by LSB
shift -- see gen_vpu_golden_from_hw.py's functional check and the chat
writeup for how this was confirmed against the RTL and against
rtl_alpha_table.csv/rtl_scalar_constants.csv). Native I/O LSB, input
quantized to the format's own LSB (not clipped) for the exact-math reference,
matching final_table.csv's methodology (n=3000, seed=50, uniform U(-8,8)).
No RTL touched -- read-only analysis."""
import csv
import math
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.dirname(__file__))

import numpy as np  # noqa: E402
import precision_sweep as ps  # noqa: E402
import precision_analysis as pa  # noqa: E402
import precision_analysis_v3 as v3  # noqa: E402

OUT_DIR = os.path.join(os.path.dirname(__file__), "out")
os.makedirs(OUT_DIR, exist_ok=True)

# name -> (int_bits, frac_w, n_anchors, lut_idx_w, anchor_q_bits), matching
# what was actually synthesized this round. All 6 formats use the original
# 8-entry Q0.8 anchor table (a 10/12/16-bit widened table was tried and
# reverted: no measurable accuracy gain, see chat writeup).
FORMATS = [
    ("Q4.4", 4, 4, 8, 3, 8),
    ("Q4.6", 4, 6, 8, 3, 8),
    ("Q4.8", 4, 8, 8, 3, 8),
    ("Q6.4", 6, 4, 8, 3, 8),
    ("Q8.4", 8, 4, 8, 3, 8),
    ("Q12.4", 12, 4, 8, 3, 8),
]

# As-shipped constants confirmed to match the RTL (see item 1 writeup):
#   alpha: regions=None -> ps._ALPHA_REGIONS = [(1,27/16),(2,26/16),(3,25/16),(999,24/16)]
#   ln(sqrt(8)): ps._RM_CONST_LN_SQRT_N_Q44 = 17/16 = 1.0625, rescaled by LSB shift
#   (NOT v3._RM_CONST_TRUE = 1.0397207708399179, which is the *re-optimized*
#   constant from an earlier, never-implemented design-exploration round --
#   using it at FRAC_W=6/8 gives codes 67/266 instead of the true as-shipped
#   rescaled codes 68/272; they only coincide at FRAC_W=4 where both round to 17)
ALPHA_REGIONS = None  # -> ps._ALPHA_REGIONS default
LN_SQRT_N_CONST = ps._RM_CONST_LN_SQRT_N_Q44
W_MAC_TRUNC_BITS = 16


def eval_format(int_bits, frac_w, n_anchors, lut_idx_w, anchor_q_bits, real_vecs):
    ext_frac_w = frac_w  # native I/O mode
    io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1

    gelu_sq_errs = []
    gelu_abs_errs = []
    rms_sq_errs = []
    tvd_list = []

    for row in real_vecs:
        q = np.round(row * (1 << ext_frac_w)) / float(1 << ext_frac_w)  # quantized, NOT clipped
        gexact = np.array([pa.gelu_exact(v) for v in q])
        rexact = pa.rmsnorm_exact(q)
        sexact = pa.softmax_exact(q)

        codes = np.clip(np.round(row * (1 << ext_frac_w)), io_lo, io_hi).astype(np.int64)

        g = v3.gelu_precision_v3(codes, int_bits, frac_w, ext_frac_w,
                                  regions=ALPHA_REGIONS, n_anchors_override=n_anchors,
                                  lut_idx_w=lut_idx_w, anchor_q_bits_override=anchor_q_bits).astype(np.float64) / (1 << ext_frac_w)
        r = v3.rmsnorm_precision_v3(codes, int_bits, frac_w, ext_frac_w,
                                     const_value=LN_SQRT_N_CONST, n_anchors_override=n_anchors,
                                     lut_idx_w=lut_idx_w, w_mac_trunc_bits=W_MAC_TRUNC_BITS,
                                     anchor_q_bits_override=anchor_q_bits).astype(np.float64) / (1 << ext_frac_w)
        s = v3.softmax_precision_v3(codes, int_bits, frac_w, ext_frac_w,
                                     n_anchors_override=n_anchors, lut_idx_w=lut_idx_w,
                                     anchor_q_bits_override=anchor_q_bits).astype(np.float64) / 255.0

        g_err = g - gexact
        gelu_sq_errs.append(np.mean(g_err ** 2))
        gelu_abs_errs.append(np.max(np.abs(g_err)))

        r_err = r - rexact
        rms_sq_errs.append(np.mean(r_err ** 2))

        s_sum = s.sum()
        s_renorm = s / s_sum if s_sum > 1e-12 else s
        tvd_list.append(pa.tvd(s_renorm, sexact))

    return {
        "gelu_rmse": math.sqrt(float(np.mean(gelu_sq_errs))),
        "gelu_maxabs": float(np.max(gelu_abs_errs)),
        "rmsnorm_rmse": math.sqrt(float(np.mean(rms_sq_errs))),
        "softmax_tvd_renorm_mean": float(np.mean(tvd_list)),
    }


def main():
    n_vectors = 3000
    seed = 50
    rows = []

    # --- item 2: uniform U(-8,8), native LSB, n=3000 seed=50 (final_table.csv methodology) ---
    uniform_vecs = pa.gen_distribution("uniform", n_vectors, 8, seed)
    item2 = {}
    for name, int_bits, frac_w, n_anchors, lut_idx_w, anchor_q_bits in FORMATS:
        item2[name] = eval_format(int_bits, frac_w, n_anchors, lut_idx_w, anchor_q_bits, uniform_vecs)
        print(f"[item2] {name}: {item2[name]}")

    # --- item 3: gauss sigma=16 range point, same n/seed ---
    gauss16_vecs = pa.gen_distribution("gauss16", n_vectors, 8, seed)
    item3 = {}
    for name, int_bits, frac_w, n_anchors, lut_idx_w, anchor_q_bits in FORMATS:
        item3[name] = eval_format(int_bits, frac_w, n_anchors, lut_idx_w, anchor_q_bits, gauss16_vecs)
        print(f"[item3] {name}: {item3[name]}")

    for name, int_bits, frac_w, n_anchors, lut_idx_w, anchor_q_bits in FORMATS:
        rows.append({
            "config": name,
            "int_bits": int_bits,
            "frac_w": frac_w,
            "anchor_q_bits": anchor_q_bits,
            "n_vectors": n_vectors,
            "seed": seed,
            "gelu_rmse_uniform": item2[name]["gelu_rmse"],
            "gelu_maxabs_uniform": item2[name]["gelu_maxabs"],
            "rmsnorm_rmse_uniform": item2[name]["rmsnorm_rmse"],
            "softmax_tvd_renorm_uniform": item2[name]["softmax_tvd_renorm_mean"],
            "gelu_rmse_gauss16": item3[name]["gelu_rmse"],
            "rmsnorm_rmse_gauss16": item3[name]["rmsnorm_rmse"],
        })

    out_path = os.path.join(OUT_DIR, "post_rtl_error_table.csv")
    fieldnames = ["config", "int_bits", "frac_w", "anchor_q_bits", "n_vectors", "seed",
                  "gelu_rmse_uniform", "gelu_maxabs_uniform", "rmsnorm_rmse_uniform",
                  "softmax_tvd_renorm_uniform", "gelu_rmse_gauss16", "rmsnorm_rmse_gauss16"]
    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    print(f"\nwrote {out_path} ({len(rows)} rows)")


if __name__ == "__main__":
    main()
