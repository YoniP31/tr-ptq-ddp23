#!/usr/bin/env python3
"""
tools/scripts/vpu_precision_archive/precision_analysis_v4.py -- fourth round: RTL-ready
constants, golden vectors, a proper supported-range characterization,
headline numbers with explicit reproducibility parameters, a Gaussian-
weighted alpha re-optimization, and a reconciliation of the io_lsb numbers.
Native I/O LSB mode throughout (ext_frac_w == frac_w), per this round's
instruction. Python-only, no RTL touched.
"""
import csv as csvmod
import math
import os
import sys

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.dirname(__file__))

import precision_sweep as ps  # noqa: E402
import precision_analysis as pa  # noqa: E402
import precision_analysis_v2 as v2  # noqa: E402
import precision_analysis_v3 as v3  # noqa: E402

OUT_DIR = os.path.join(os.path.dirname(__file__), "out")
os.makedirs(OUT_DIR, exist_ok=True)


def write_csv(path, rows, fieldnames):
    with open(path, "w", newline="") as f:
        w = csvmod.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    print(f"wrote {path} ({len(rows)} rows)")


CONST_CONFIGS = [("Q4.4", 4, 4), ("Q5.5", 5, 5), ("Q6.6", 6, 6), ("Q8.8", 8, 8), ("Q12.4", 12, 4)]


def to_hex(code, n_bits):
    n_bytes = (n_bits + 7) // 8
    mask = (1 << (n_bytes * 8)) - 1
    return "0x" + format(code & mask, f"0{n_bytes * 2}X")


# =============================================================================
# ITEM 5 -- generalized alpha optimizer over an arbitrary weighted real-x
# evaluation set (uniform-256-codes is one special case of this).
# =============================================================================
def _gelu_eval_on_samples(int_bits, frac_w, region_bounds, region_coef_codes, x_real_samples):
    scale = 1 << frac_w
    one = scale
    n_anchors = max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1

    out = np.empty(len(x_real_samples), dtype=np.float64)
    for idx, x_real in enumerate(x_real_samples):
        x_real = max(-(1 << (int_bits - 1)), min((1 << (int_bits - 1)) - 1e-9, x_real))
        x = int(round(x_real * scale))
        x = max(lo, min(hi, x))
        absx = abs(x / scale)
        coef_code = region_coef_codes[-1]
        for ub, cc in zip(region_bounds, region_coef_codes):
            if absx < ub:
                coef_code = cc
                break
        x_wide = x  # already at frac_w scale (native mode: ext_frac_w==frac_w)
        product = x_wide * coef_code
        x_scaled = product >> frac_w
        alpha = -abs(max(lo, min(hi, x_scaled)))

        E = ps._tr_exp_eval(alpha, frac_w, anchors, anchor_q_bits)
        pre_ln = E + one
        ln_val = ps._tr_ln_eval(pre_ln, frac_w, int_bits + frac_w)
        neg_ln = max(lo, min(hi, -ln_val))
        recip = ps._tr_exp_eval(neg_ln, frac_w, anchors, anchor_q_bits)
        sigma = (one - recip) if x < 0 else recip
        product2 = x * sigma
        y = product2 >> frac_w
        out[idx] = max(lo, min(hi, y)) / scale
    return out


def _optimize_alpha_weighted(int_bits, frac_w, region_bounds, init_codes, x_real_samples, n_iters=4):
    exact_ref = np.array([pa.gelu_exact(v) for v in x_real_samples])
    coef_codes = list(init_codes)
    scale = 1 << frac_w

    def rmse_of(cc):
        out = _gelu_eval_on_samples(int_bits, frac_w, region_bounds, cc, x_real_samples)
        return float(np.sqrt(np.mean((out - exact_ref) ** 2)))

    best_rmse = rmse_of(coef_codes)
    for _ in range(n_iters):
        improved = False
        for r in range(len(coef_codes)):
            best_local = coef_codes[r]
            for delta in range(-max(4, scale // 4), max(4, scale // 4) + 1):
                trial = list(coef_codes)
                trial[r] = coef_codes[r] + delta
                if trial[r] <= 0:
                    continue
                rmse = rmse_of(trial)
                if rmse < best_rmse:
                    best_rmse = rmse
                    best_local = trial[r]
                    improved = True
            coef_codes[r] = best_local
        if not improved:
            break
    return coef_codes, best_rmse


def alpha_objective_comparison(n_iters=4, n_gauss_samples=4000, seed=20):
    rng = np.random.default_rng(seed)
    rows = []
    codes_256 = np.arange(-128, 128)
    uniform_samples = codes_256.astype(np.float64) / 16.0  # int8-code-uniform, matches earlier rounds

    for name, int_bits, frac_w in CONST_CONFIGS:
        base_bounds = [ub for ub, _ in ps._ALPHA_REGIONS]
        base_codes = [round(c * (1 << frac_w)) for _, c in ps._ALPHA_REGIONS]

        # objective A: uniform over int8 codes (same as prior rounds)
        opt_u, rmse_u = v2._optimize_alpha_coeffs(int_bits, frac_w, base_bounds, base_codes, n_iters=n_iters)

        # objective B: Gaussian sigma in {1,2} real units, mixed -- "like real activations"
        gauss_samples = np.concatenate([
            rng.normal(0, 1.0, n_gauss_samples // 2),
            rng.normal(0, 2.0, n_gauss_samples // 2),
        ])
        gauss_samples = np.clip(gauss_samples, -(1 << (int_bits - 1)), (1 << (int_bits - 1)) - 1e-6)
        opt_g, rmse_g = _optimize_alpha_weighted(int_bits, frac_w, base_bounds, base_codes, gauss_samples, n_iters=n_iters)

        # cross-evaluate: each optimum scored on BOTH evaluation sets
        rmse_u_on_gauss = float(np.sqrt(np.mean(
            (_gelu_eval_on_samples(int_bits, frac_w, base_bounds, opt_u, gauss_samples) -
             np.array([pa.gelu_exact(v) for v in gauss_samples])) ** 2)))
        rmse_g_on_uniform = float(np.sqrt(np.mean(
            (_gelu_eval_on_samples(int_bits, frac_w, base_bounds, opt_g, uniform_samples) -
             np.array([pa.gelu_exact(v) for v in uniform_samples])) ** 2)))

        rows.append({
            "config": name,
            "uniform_opt_codes": opt_u, "uniform_opt_rmse_on_uniform": rmse_u, "uniform_opt_rmse_on_gauss": rmse_u_on_gauss,
            "gauss_opt_codes": opt_g, "gauss_opt_rmse_on_gauss": rmse_g, "gauss_opt_rmse_on_uniform": rmse_g_on_uniform,
        })
    return rows


# =============================================================================
# ITEM 1 -- RTL-ready constants
# =============================================================================
def build_rtl_constants(configs=CONST_CONFIGS, alpha_opt_rows=None):
    alpha_lookup = {r["config"]: r for r in alpha_opt_rows} if alpha_opt_rows else {}
    alpha_rows, anchor_rows, scalar_rows, clamp_rows = [], [], [], []

    variants = []
    for name, int_bits, frac_w in configs:
        variants.append((f"{name} (re-optimized)", int_bits, frac_w, "reoptimized"))
        if name == "Q4.4":
            variants.append((f"{name} (as-shipped)", int_bits, frac_w, "shipped"))

    for label, int_bits, frac_w, kind in variants:
        scale = 1 << frac_w
        n_anchors = max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
        anchor_q_bits = max(frac_w, 8)
        anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
        lut_idx_w = max(3, (n_anchors - 1).bit_length())
        lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
        word_w = int_bits + frac_w

        if kind == "shipped":
            regions = ps._ALPHA_REGIONS
            codes = [round(c * scale) for _, c in regions]
            const_val = ps._RM_CONST_LN_SQRT_N_Q44
            quad_mode = "MODE1 (8-bit K-map, real as-shipped RTL)"
            quad_shift = "n/a (K-map, not a shift)"
        else:
            cfg_short = label.split(" ")[0]
            if cfg_short in alpha_lookup:
                codes = alpha_lookup[cfg_short]["uniform_opt_codes"]
            else:
                base_bounds = [ub for ub, _ in ps._ALPHA_REGIONS]
                base_codes = [round(c * scale) for _, c in ps._ALPHA_REGIONS]
                codes, _ = v2._optimize_alpha_coeffs(int_bits, frac_w, base_bounds, base_codes)
            regions = ps._ALPHA_REGIONS
            const_val = v3._RM_CONST_TRUE
            quad_mode = "MODE2 (generic delta*delta multiplier)"
            quad_shift = f"quad_out = (delta*delta) >> {frac_w + 1}"

        for (ub, _), code in zip(regions, codes):
            ub_code = "inf" if ub > 100 else round(ub * scale)
            alpha_rows.append({"config": label, "region_ub_real": ub, "region_ub_code": ub_code,
                                "alpha_coef_code": code, "alpha_coef_real": code / scale})

        for i, a in enumerate(anchors):
            anchor_rows.append({"config": label, "anchor_idx": i + 1, "k_real": -(i + 1),
                                 "anchor_code_Q0_qbits": a, "anchor_q_bits": anchor_q_bits,
                                 "anchor_real": a / (1 << anchor_q_bits)})

        const_code = round(const_val * scale)
        scalar_rows.append({
            "config": label, "word_width_bits": word_w, "int_bits": int_bits, "frac_w": frac_w,
            "n_anchors": n_anchors, "lut_idx_w_bits": lut_idx_w, "anchor_q_bits": anchor_q_bits,
            "ln_sqrt_n_real": const_val, "ln_sqrt_n_code": const_code, "ln_sqrt_n_hex": to_hex(const_code, word_w),
            "quadratic_divider_mode": quad_mode, "quadratic_divider_shift": quad_shift,
        })

        ext_frac_w = frac_w  # native mode
        io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1
        clamps = [
            ("alpha_stabilizer_out", lo, hi, word_w),
            ("ln_val (pre-negate)", lo, hi, word_w),
            ("neg_ln", lo, hi, word_w),
            ("ctrl_scalar (rmsnorm)", lo, hi, word_w),
            ("ln_S / sub_val2 (softmax z)", lo, hi, word_w),
            ("inv_rms (rmsnorm, unsigned)", 0, hi, word_w),
            ("gelu_out (native I/O)", io_lo, io_hi, int_bits + ext_frac_w),
            ("rmsnorm_out (native I/O)", io_lo, io_hi, int_bits + ext_frac_w),
            ("softmax_out (fixed Q0.8 unsigned, HW-fixed regardless of config)", 0, 255, 8),
        ]
        for reg_name, clo, chi, bits in clamps:
            clamp_rows.append({"config": label, "register": reg_name, "lo_code": clo, "hi_code": chi,
                                "bits": bits, "lo_hex": to_hex(clo, bits), "hi_hex": to_hex(chi, bits)})

    return alpha_rows, anchor_rows, scalar_rows, clamp_rows


# =============================================================================
# ITEM 2 -- golden vectors
# =============================================================================
GOLDEN_CONFIGS = [("Q4.4_shipped", 4, 4, "shipped"), ("Q4.4_retuned", 4, 4, "reopt"),
                   ("Q5.5", 5, 5, "reopt"), ("Q6.6", 6, 6, "reopt"),
                   ("Q8.8", 8, 8, "reopt"), ("Q12.4", 12, 4, "reopt")]


def _softmax_v3_with_z(x_code, int_bits, frac_w, ext_frac_w, n_anchors_override=None, lut_idx_w=None, anchor_q_bits_override=None):
    n_anchors = n_anchors_override if n_anchors_override is not None else max(min(ps.EXP_ANCHOR_HORIZON, (1 << (int_bits - 1)) - 1) if int_bits > 1 else ps.EXP_ANCHOR_HORIZON, 8)
    anchor_q_bits = anchor_q_bits_override if anchor_q_bits_override is not None else max(frac_w, 8)
    anchors = ps._exp_anchor_table(n_anchors, anchor_q_bits)
    scale = 1 << frac_w
    io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1

    max_x = int(np.max(x_code))
    S = 0
    for i in range(8):
        d = max(io_lo, min(io_hi, int(x_code[i]) - max_x))
        d_wide = round(d * (scale / float(1 << ext_frac_w)))
        S += ps._tr_exp_eval_raw(d_wide, frac_w, anchors, anchor_q_bits, lut_idx_w)
    slice16 = (S >> anchor_q_bits) & 0xFFFFFFFFFFFFFFFF
    ln_S = ps._tr_ln_eval(max(slice16, 0), frac_w, int_bits + frac_w)
    lo, hi = -(1 << (int_bits + frac_w - 1)), (1 << (int_bits + frac_w - 1)) - 1
    ln_S = max(lo, min(hi, ln_S))
    max_x_wide = round(max_x * (scale / float(1 << ext_frac_w)))
    sub_val2 = max(lo, min(hi, max_x_wide + ln_S))

    out = np.empty(8, dtype=np.int64)
    for i in range(8):
        d2_wide = round(int(x_code[i]) * (scale / float(1 << ext_frac_w))) - sub_val2
        d2_wide = max(lo, min(hi, d2_wide))
        raw = ps._tr_exp_eval_raw(d2_wide, frac_w, anchors, anchor_q_bits, lut_idx_w)
        shifted = raw >> (anchor_q_bits + frac_w - 8)
        out[i] = max(0, min(255, shifted))
    return out, sub_val2


def _make_gelu_fn(int_bits, frac_w, ext_frac_w, kind, alpha_lookup):
    if kind == "shipped":
        regions = ps._ALPHA_REGIONS
    else:
        codes = alpha_lookup.get(f"Q{int_bits}.{frac_w}")
        base_bounds = [ub for ub, _ in ps._ALPHA_REGIONS]
        if codes is None:
            base_codes = [round(c * (1 << frac_w)) for _, c in ps._ALPHA_REGIONS]
            codes, _ = v2._optimize_alpha_coeffs(int_bits, frac_w, base_bounds, base_codes)
        regions = list(zip(base_bounds, codes))
    return lambda codes8: v3.gelu_precision_v3(codes8, int_bits, frac_w, ext_frac_w, regions=regions)


def _make_rmsnorm_fn(int_bits, frac_w, ext_frac_w, kind):
    const_val = ps._RM_CONST_LN_SQRT_N_Q44 if kind == "shipped" else v3._RM_CONST_TRUE
    return lambda codes8: v3.rmsnorm_precision_v3(codes8, int_bits, frac_w, ext_frac_w, const_value=const_val)


def golden_vectors(alpha_opt_rows, n_random=2000, seed=30):
    alpha_lookup = {r["config"]: r["uniform_opt_codes"] for r in alpha_opt_rows}
    rng = np.random.default_rng(seed)
    all_files = []

    for name, int_bits, frac_w, kind in GOLDEN_CONFIGS:
        ext_frac_w = frac_w
        io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1
        word_w = int_bits + ext_frac_w

        gelu_fn = _make_gelu_fn(int_bits, frac_w, ext_frac_w, kind, alpha_lookup)
        rms_fn = _make_rmsnorm_fn(int_bits, frac_w, ext_frac_w, kind)

        vectors = []
        for _ in range(n_random):
            v = rng.integers(io_lo, io_hi + 1, size=8, dtype=np.int64)
            vectors.append(("random", v))
        vectors.append(("edge_max", np.full(8, io_hi, dtype=np.int64)))
        vectors.append(("edge_min", np.full(8, io_lo, dtype=np.int64)))
        vectors.append(("edge_zero", np.zeros(8, dtype=np.int64)))
        vectors.append(("edge_all_equal_mid", np.full(8, (io_hi + io_lo) // 4, dtype=np.int64)))
        outlier_vec = np.zeros(8, dtype=np.int64)
        outlier_vec[3] = io_hi
        vectors.append(("edge_single_outlier_max", outlier_vec))
        outlier_vec2 = np.zeros(8, dtype=np.int64)
        outlier_vec2[5] = io_lo
        vectors.append(("edge_single_outlier_min", outlier_vec2))

        rows = []
        for vid, (category, x) in enumerate(vectors):
            g = gelu_fn(x)
            r = rms_fn(x)
            s, z = _softmax_v3_with_z(x, int_bits, frac_w, ext_frac_w)
            for lane in range(8):
                rows.append({
                    "vector_id": vid, "category": category, "lane": lane,
                    "x_code": int(x[lane]), "x_hex": to_hex(int(x[lane]), word_w),
                    "gelu_out_code": int(g[lane]), "gelu_out_hex": to_hex(int(g[lane]), word_w),
                    "rmsnorm_out_code": int(r[lane]), "rmsnorm_out_hex": to_hex(int(r[lane]), word_w),
                    "softmax_out_code": int(s[lane]), "softmax_out_hex": to_hex(int(s[lane]), 8),
                    "softmax_zout_code": int(z), "softmax_zout_hex": to_hex(int(z), word_w),
                })
        path = os.path.join(OUT_DIR, f"golden_{name}.csv")
        write_csv(path, rows, list(rows[0].keys()))
        all_files.append(path)
    return all_files


# =============================================================================
# ITEM 3 -- supported range: sigma sweep + explicit outlier magnitudes
# =============================================================================
def supported_range(configs=None, n_vec=800, vec_len=8, seed=40):
    configs = configs or [("Q4.4", 4, 4), ("Q5.5", 5, 5), ("Q6.6", 6, 6), ("Q8.8", 8, 8), ("Q12.4", 12, 4)]
    sigmas = [1, 2, 3, 4, 6, 8, 12, 16, 24, 32]
    outlier_mags = [50, 100, 300, 1000]

    alpha_opt = {}
    for name, int_bits, frac_w in configs:
        base_bounds = [ub for ub, _ in ps._ALPHA_REGIONS]
        base_codes = [round(c * (1 << frac_w)) for _, c in ps._ALPHA_REGIONS]
        codes, _ = v2._optimize_alpha_coeffs(int_bits, frac_w, base_bounds, base_codes)
        alpha_opt[name] = list(zip(base_bounds, codes))

    def eval_batch(name, int_bits, frac_w, real_vecs):
        ext_frac_w = frac_w
        io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1
        regions = alpha_opt[name]
        g_err, r_err, s_err = [], [], []
        for row in real_vecs:
            gexact, rexact, sexact = v3.compute_refs(row, ext_frac_w)
            codes = np.clip(np.round(row * (1 << ext_frac_w)), io_lo, io_hi).astype(np.int64)
            g = v3.gelu_precision_v3(codes, int_bits, frac_w, ext_frac_w, regions=regions).astype(np.float64) / (1 << ext_frac_w)
            r = v3.rmsnorm_precision_v3(codes, int_bits, frac_w, ext_frac_w, const_value=v3._RM_CONST_TRUE).astype(np.float64) / (1 << ext_frac_w)
            s = v3.softmax_precision_v3(codes, int_bits, frac_w, ext_frac_w).astype(np.float64) / 255.0
            g_err.append(np.mean((g - gexact) ** 2))
            r_err.append(np.mean((r - rexact) ** 2))
            s_err.append(np.mean((s - sexact) ** 2))
        return math.sqrt(float(np.mean(g_err))), math.sqrt(float(np.mean(r_err))), math.sqrt(float(np.mean(s_err)))

    rows = []
    supported = {}
    rng = np.random.default_rng(seed)
    for name, int_bits, frac_w in configs:
        uniform_vecs = rng.uniform(-8, 8, size=(n_vec, vec_len))
        g0, r0, s0 = eval_batch(name, int_bits, frac_w, uniform_vecs)
        rows.append({"config": name, "sweep": "in_range_uniform", "sigma_or_mag": "n/a",
                     "gelu_rmse": g0, "rmsnorm_rmse": r0, "softmax_rmse": s0})
        supported[name] = {"gelu": None, "rmsnorm": None, "softmax": None,
                            "gelu_base": g0, "rmsnorm_base": r0, "softmax_base": s0}

        for sigma in sigmas:
            gvecs = rng.normal(0, sigma, size=(n_vec, vec_len))
            g, r, s = eval_batch(name, int_bits, frac_w, gvecs)
            rows.append({"config": name, "sweep": f"gauss_sigma={sigma}", "sigma_or_mag": sigma,
                         "gelu_rmse": g, "rmsnorm_rmse": r, "softmax_rmse": s})
            # sigmas is ascending, so the last sigma that still satisfies the
            # 2x bound is exactly "the largest sigma at which RMSE stays
            # within 2x its in-range value" -- a plain running update, no
            # need to special-case None/already-set.
            for op, val, base in [("gelu", g, g0), ("rmsnorm", r, r0), ("softmax", s, s0)]:
                if val <= 2 * base:
                    supported[name][op] = sigma

        for mag in outlier_mags:
            ovecs = np.zeros((n_vec, vec_len))
            for i in range(n_vec):
                j = rng.integers(0, vec_len)
                ovecs[i, j] = mag * (1 if rng.random() < 0.5 else -1)
            g, r, s = eval_batch(name, int_bits, frac_w, ovecs)
            rows.append({"config": name, "sweep": f"outlier_mag={mag}", "sigma_or_mag": mag,
                         "gelu_rmse": g, "rmsnorm_rmse": r, "softmax_rmse": s})

    supported_rows = []
    for name, d in supported.items():
        supported_rows.append({"config": name,
                                "largest_sigma_within_2x_gelu": d["gelu"], "largest_sigma_within_2x_rmsnorm": d["rmsnorm"],
                                "largest_sigma_within_2x_softmax": d["softmax"],
                                "gelu_inrange_rmse": d["gelu_base"], "rmsnorm_inrange_rmse": d["rmsnorm_base"],
                                "softmax_inrange_rmse": d["softmax_base"]})
    return rows, supported_rows


# =============================================================================
# ITEM 4 -- final headline numbers, explicit reproducibility parameters
# =============================================================================
def final_table(n_vec=3000, seed=50):
    configs = [("Q4.4_shipped", 4, 4, "shipped"), ("Q4.4_retuned", 4, 4, "reopt"),
               ("Q5.5", 5, 5, "reopt"), ("Q8.8", 8, 8, "reopt"), ("Q12.4", 12, 4, "reopt")]
    rng = np.random.default_rng(seed)
    real_vecs = rng.uniform(-8, 8, size=(n_vec, 8))  # "uniform in-range" distribution, real units, +-8

    rows = []
    for name, int_bits, frac_w, kind in configs:
        ext_frac_w = frac_w
        io_lo, io_hi = -(1 << (int_bits + ext_frac_w - 1)), (1 << (int_bits + ext_frac_w - 1)) - 1
        const_val = ps._RM_CONST_LN_SQRT_N_Q44 if kind == "shipped" else v3._RM_CONST_TRUE
        if kind == "shipped":
            regions = ps._ALPHA_REGIONS
        else:
            base_bounds = [ub for ub, _ in ps._ALPHA_REGIONS]
            base_codes = [round(c * (1 << frac_w)) for _, c in ps._ALPHA_REGIONS]
            codes, _ = v2._optimize_alpha_coeffs(int_bits, frac_w, base_bounds, base_codes)
            regions = list(zip(base_bounds, codes))

        g_err, r_err, s_tvd = [], [], []
        for row in real_vecs:
            gexact, rexact, sexact = v3.compute_refs(row, ext_frac_w)
            codes = np.clip(np.round(row * (1 << ext_frac_w)), io_lo, io_hi).astype(np.int64)
            g = v3.gelu_precision_v3(codes, int_bits, frac_w, ext_frac_w, regions=regions).astype(np.float64) / (1 << ext_frac_w)
            r = v3.rmsnorm_precision_v3(codes, int_bits, frac_w, ext_frac_w, const_value=const_val).astype(np.float64) / (1 << ext_frac_w)
            s = v3.softmax_precision_v3(codes, int_bits, frac_w, ext_frac_w).astype(np.float64) / 255.0
            g_err.append(np.mean((g - gexact) ** 2))
            r_err.append(np.mean((r - rexact) ** 2))
            s_renorm = s / max(s.sum(), 1e-12)
            s_tvd.append(pa.tvd(s_renorm, sexact))

        rows.append({
            "config": name, "n_vectors": n_vec, "seed": seed,
            "distribution": "uniform real-valued, elementwise U(-8,8), 8-wide vectors, native I/O LSB=2^-frac_w",
            "gelu_rmse": math.sqrt(float(np.mean(g_err))),
            "rmsnorm_rmse": math.sqrt(float(np.mean(r_err))),
            "softmax_tvd_renorm_mean": float(np.mean(s_tvd)),
        })
    return rows


if __name__ == "__main__":
    print("=" * 78, "\nITEM 5 -- alpha objective: uniform vs Gaussian(sigma 1,2)\n", "=" * 78)
    alpha_rows = alpha_objective_comparison()
    alpha_csv_rows = []
    for r in alpha_rows:
        print(f"  {r['config']}: uniform_opt_codes={r['uniform_opt_codes']} rmse_on_uniform={r['uniform_opt_rmse_on_uniform']:.5f} rmse_on_gauss={r['uniform_opt_rmse_on_gauss']:.5f}")
        print(f"           gauss_opt_codes={r['gauss_opt_codes']} rmse_on_gauss={r['gauss_opt_rmse_on_gauss']:.5f} rmse_on_uniform={r['gauss_opt_rmse_on_uniform']:.5f}")
        alpha_csv_rows.append({
            "config": r["config"], "uniform_opt_codes": r["uniform_opt_codes"],
            "uniform_opt_rmse_on_uniform": r["uniform_opt_rmse_on_uniform"], "uniform_opt_rmse_on_gauss": r["uniform_opt_rmse_on_gauss"],
            "gauss_opt_codes": r["gauss_opt_codes"], "gauss_opt_rmse_on_gauss": r["gauss_opt_rmse_on_gauss"],
            "gauss_opt_rmse_on_uniform": r["gauss_opt_rmse_on_uniform"],
        })
    write_csv(os.path.join(OUT_DIR, "alpha_objective_comparison.csv"), alpha_csv_rows, list(alpha_csv_rows[0].keys()))

    print("\n" + "=" * 78, "\nITEM 1 -- RTL-ready constants\n", "=" * 78)
    alpha_r, anchor_r, scalar_r, clamp_r = build_rtl_constants(alpha_opt_rows=alpha_rows)
    write_csv(os.path.join(OUT_DIR, "rtl_alpha_table.csv"), alpha_r, list(alpha_r[0].keys()))
    write_csv(os.path.join(OUT_DIR, "rtl_anchor_table.csv"), anchor_r, list(anchor_r[0].keys()))
    write_csv(os.path.join(OUT_DIR, "rtl_scalar_constants.csv"), scalar_r, list(scalar_r[0].keys()))
    write_csv(os.path.join(OUT_DIR, "rtl_clamp_bounds.csv"), clamp_r, list(clamp_r[0].keys()))

    print("\n" + "=" * 78, "\nITEM 2 -- golden vectors\n", "=" * 78)
    golden_vectors(alpha_rows)

    print("\n" + "=" * 78, "\nITEM 3 -- supported range\n", "=" * 78)
    range_rows, supported_rows = supported_range()
    write_csv(os.path.join(OUT_DIR, "supported_range_sweep.csv"), range_rows,
              ["config", "sweep", "sigma_or_mag", "gelu_rmse", "rmsnorm_rmse", "softmax_rmse"])
    write_csv(os.path.join(OUT_DIR, "supported_range_summary.csv"), supported_rows, list(supported_rows[0].keys()))
    for r in supported_rows:
        print(f"  {r}")

    print("\n" + "=" * 78, "\nITEM 4 -- final headline numbers\n", "=" * 78)
    final_rows = final_table()
    write_csv(os.path.join(OUT_DIR, "final_table.csv"), final_rows, list(final_rows[0].keys()))
    for r in final_rows:
        print(f"  {r}")

    print("\nDone. CSVs in", OUT_DIR)
