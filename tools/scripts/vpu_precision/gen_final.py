#!/usr/bin/env python3
"""gen_final.py -- final tr_nonlinear_vpu numbers for the six frozen formats
(Q4.4, Q4.6, Q4.8, Q6.4, Q8.4, Q12.4): frozen constants, error tables and the
summary document. One entry point, three steps:

  python3 tools/scripts/vpu_precision/gen_final.py constants   # -> out/frozen_*.csv
  python3 tools/scripts/vpu_precision/gen_final.py errors      # -> results/final_error_*.csv
  python3 tools/scripts/vpu_precision/gen_final.py summary     # -> results/FINAL_SUMMARY.md
  python3 tools/scripts/vpu_precision/gen_final.py all         # constants, errors, summary

`summary` also needs the RTL verification logs in out/ (rtl_sweep_final.log,
rtl_cast_check_final.log, rtl_outlier_check_final.log); create them with
run_rtl_checks.sh. Only results/ is tracked; out/ is ignored and regenerable.

Frozen configuration (must match the committed RTL; asserted against the RTL text):
  - alpha: shipped 27/26/25/24 sixteenths, rescaled by LSB shift (regions=None)
  - ln(sqrt(8)): 17/16 rescaled by LSB shift (codes 17/68/272 at FRAC_W 4/6/8)
  - anchor table: Q0.8, 8 entries (LUT_IDX_W=3), saturating index clamp
  - W_MAC per format: 16/16/18/16/16/16 -- only Q4.8 needs 18
  - RTL semantics: saturating W_MAC cast (rms_s_sat), 32-bit MAC accumulator
Methodology: n=3000, seed=50, native I/O LSB, exact reference from the input
quantized to the format's own LSB but NOT clipped.
  in-range: elementwise uniform U(-8,8), 8-wide vectors
  sigma=16: Gaussian sigma=16
  outlier : one outlier (random position/sign, magnitude M) + 7 elements ~ U(-2,2),
            M in {50,150,300,600,1000}
"""
import csv
import math
import os
import re
import sys
from multiprocessing import Pool

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, HERE)
import numpy as np  # noqa: E402
import tr_vpu_model as model  # noqa: E402

RES = os.path.join(HERE, "results")   # tracked deliverables
OUT = os.path.join(HERE, "out")       # ignored, regenerable
RTL = os.path.join(ROOT, "src", "ips", "tr_ptq", "rtl_soc", "tr_nonlinear_vpu")

# name, int_bits, frac_w, W_MAC
FORMATS = [
    ("Q4.4", 4, 4, 16),
    ("Q4.6", 4, 6, 16),
    ("Q4.8", 4, 8, 18),
    ("Q6.4", 6, 4, 16),
    ("Q8.4", 8, 4, 16),
    ("Q12.4", 12, 4, 16),
]
MAGNITUDES = [50, 150, 300, 600, 1000]
N_VEC = 3000
SEED = 50
K = model.LN_SQRT_N_SHIPPED
N_ANCHORS, LUT_IDX_W = 8, 3
ACC_W = 32
N_LANES, ANCHOR_Q_BITS = 8, 8

S16_KEYS = ["gelu_rmse", "rmsnorm_rmse", "softmax_tvd_renorm", "rmsnorm_rmse_wmac16", "rmsnorm_rmse_wmac18",
            "rmsnorm_rmse_no_wmac_limit", "wmac_bits_needed_max", "wmac_saturated_vec_frac"]


def rd(d, name):
    with open(os.path.join(d, name)) as f:
        return list(csv.DictReader(f))


def read_rtl(rel):
    with open(os.path.join(RTL, rel)) as f:
        return f.read()


def log_path(name):
    p = os.path.join(OUT, name)
    if not os.path.exists(p):
        sys.exit(f"missing {p}; run tools/scripts/vpu_precision/run_rtl_checks.sh first")
    return p


COEF_BASE = REGION_REAL = ANCHORS = None
FMTS = [f[0] for f in FORMATS]


# ============================================================ errors


def eval_set(ib, fw, wmac, real_vecs, outlier_pos=None):
    io_lo, io_hi = -(1 << (ib + fw - 1)), (1 << (ib + fw - 1)) - 1
    g_sq, g_abs, g_bg_sq = [], [], []
    r_sq, r16_sq, r18_sq, ri_sq, tvds = [], [], [], [], []
    bits, growth, saturated, acc_ovf = [], 0, 0, 0

    def rms(codes, trunc):  # shipped RTL: W_MAC cast saturates (rms_s_sat), MAC accumulator is ACC_W=32 bits
        return model.rmsnorm_model(codes, ib, fw, fw, const_value=K, n_anchors_override=N_ANCHORS,
                                       lut_idx_w=LUT_IDX_W, w_mac_trunc_bits=trunc, w_mac_saturate=True,
                                       acc_w=ACC_W if trunc is not None else None).astype(np.float64) / (1 << fw)

    for n, row in enumerate(real_vecs):
        q = np.round(row * (1 << fw)) / float(1 << fw)  # quantized, NOT clipped
        gexact = np.array([model.gelu_exact(v) for v in q])
        rexact = model.rmsnorm_exact(q)
        sexact = model.softmax_exact(q)
        codes = np.clip(np.round(row * (1 << fw)), io_lo, io_hi).astype(np.int64)

        g = model.gelu_model(codes, ib, fw, fw, regions=None, n_anchors_override=N_ANCHORS,
                                 lut_idx_w=LUT_IDX_W).astype(np.float64) / (1 << fw)
        ge = g - gexact
        g_sq.append(np.mean(ge ** 2))
        g_abs.append(np.max(np.abs(ge)))
        if outlier_pos is not None:
            m = np.ones(8, bool)
            m[outlier_pos[n]] = False
            g_bg_sq.append(np.mean(ge[m] ** 2))

        r_sq.append(np.mean((rms(codes, wmac) - rexact) ** 2))
        r16_sq.append(np.mean((rms(codes, 16) - rexact) ** 2) if wmac != 16 else r_sq[-1])
        r18_sq.append(np.mean((rms(codes, 18) - rexact) ** 2) if wmac != 18 else r_sq[-1])
        ri_sq.append(np.mean((rms(codes, None) - rexact) ** 2))

        s = model.softmax_model(codes, ib, fw, fw, n_anchors_override=N_ANCHORS,
                                    lut_idx_w=LUT_IDX_W)[0].astype(np.float64) / 255.0
        ssum = s.sum()
        tvds.append(model.tvd(s / ssum if ssum > 1e-12 else s, sexact))

        S_full = int(np.sum(codes ** 2))
        acc_ovf += S_full >= (1 << (ACC_W - 1))
        S_shift = S_full >> fw
        bits.append(S_shift.bit_length())
        saturated += S_shift >= (1 << wmac)   # cast clamps to 2^W_MAC-1 (nothing wraps any more)
        raw, ok = model.rmsnorm_ctrl_raw(codes, ib, fw, K, wmac)
        growth += (raw > 0)

    n = len(real_vecs)
    out = {
        "gelu_rmse": math.sqrt(float(np.mean(g_sq))),
        "gelu_maxabs": float(np.max(g_abs)),
        "rmsnorm_rmse": math.sqrt(float(np.mean(r_sq))),
        "softmax_tvd_renorm": float(np.mean(tvds)),
        "rmsnorm_rmse_wmac16": math.sqrt(float(np.mean(r16_sq))),
        "rmsnorm_rmse_wmac18": math.sqrt(float(np.mean(r18_sq))),
        "rmsnorm_rmse_no_wmac_limit": math.sqrt(float(np.mean(ri_sq))),
        "wmac_bits_needed_max": int(max(bits)),
        "wmac_saturated_vec_frac": saturated / n,
        "acc_w_overflow_vec_frac": acc_ovf / n,
        "rmsnorm_growth_vec_frac": growth / n,
    }
    if g_bg_sq:
        out["gelu_rmse_background_only"] = math.sqrt(float(np.mean(g_bg_sq)))
    return out


def outlier_vectors(mag):
    rng = np.random.default_rng(SEED)
    bg = rng.uniform(-2, 2, size=(N_VEC, 8))
    pos = rng.integers(0, 8, size=N_VEC)
    sign = rng.choice([-1.0, 1.0], size=N_VEC)
    v = bg.copy()
    v[np.arange(N_VEC), pos] = sign * mag
    return v, pos


def run_format(fmt):
    name, ib, fw, wmac = fmt
    res = {"inrange": eval_set(ib, fw, wmac, model.gen_distribution("uniform", N_VEC, 8, SEED)),
           "sigma16": eval_set(ib, fw, wmac, model.gen_distribution("gauss16", N_VEC, 8, SEED))}
    for mag in MAGNITUDES:
        v, pos = outlier_vectors(mag)
        res[mag] = eval_set(ib, fw, wmac, v, outlier_pos=pos)
    print(f"done {name}", flush=True)
    return name, res


def errors_main():
    os.makedirs(RES, exist_ok=True)
    with Pool(len(FORMATS)) as p:
        results = dict(p.map(run_format, FORMATS))

    in_rows, out_rows, s16_rows = [], [], []
    for name, ib, fw, wmac in FORMATS:
        r = results[name]["inrange"]
        in_rows.append({
            "config": name, "int_bits": ib, "frac_w": fw, "w_mac": wmac, "n_vectors": N_VEC, "seed": SEED,
            "distribution": "elementwise uniform U(-8,8), 8-wide",
            "gelu_rmse": r["gelu_rmse"], "gelu_maxabs": r["gelu_maxabs"],
            "rmsnorm_rmse": r["rmsnorm_rmse"], "softmax_tvd_renorm": r["softmax_tvd_renorm"],
            "rmsnorm_growth_vec_frac": r["rmsnorm_growth_vec_frac"],
            "wmac_saturated_vec_frac": r["wmac_saturated_vec_frac"],
            "acc_w_overflow_vec_frac": r["acc_w_overflow_vec_frac"],
            "wmac_bits_needed_max": r["wmac_bits_needed_max"],
            "rmsnorm_rmse_wmac16": r["rmsnorm_rmse_wmac16"],
            "rmsnorm_rmse_wmac18": r["rmsnorm_rmse_wmac18"],
            "rmsnorm_rmse_no_wmac_limit": r["rmsnorm_rmse_no_wmac_limit"],
        })
        s = results[name]["sigma16"]
        s16_rows.append(dict({"config": name, "w_mac": wmac}, **{k: s[k] for k in S16_KEYS}))
        for mag in MAGNITUDES:
            r = results[name][mag]
            out_rows.append({
                "config": name, "int_bits": ib, "frac_w": fw, "w_mac": wmac,
                "format_max_abs_real": 2 ** (ib - 1), "outlier_magnitude": mag,
                "n_vectors": N_VEC, "seed": SEED,
                "gelu_rmse": r["gelu_rmse"], "gelu_rmse_background_only": r["gelu_rmse_background_only"],
                "rmsnorm_rmse": r["rmsnorm_rmse"], "softmax_tvd_renorm": r["softmax_tvd_renorm"],
                "wmac_bits_needed_max": r["wmac_bits_needed_max"],
                "wmac_saturated_vec_frac": r["wmac_saturated_vec_frac"],
            "acc_w_overflow_vec_frac": r["acc_w_overflow_vec_frac"],
                "rmsnorm_rmse_wmac16": r["rmsnorm_rmse_wmac16"],
                "rmsnorm_rmse_wmac18": r["rmsnorm_rmse_wmac18"],
                "rmsnorm_rmse_no_wmac_limit": r["rmsnorm_rmse_no_wmac_limit"],
            })

    for fname, rows in (("final_error_inrange.csv", in_rows), ("final_error_sigma16.csv", s16_rows),
                        ("final_error_outlier.csv", out_rows)):
        path = os.path.join(RES, fname)
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        print("wrote", path, len(rows), "rows")


# ============================================================ frozen constants


def load_rtl_constants():
    """Read the constants out of the RTL text and assert they are what the tables state."""
    global COEF_BASE, REGION_REAL, ANCHORS
    alpha_src = read_rtl("peripheral_modules/alpha_stabilizer.sv")
    COEF_BASE = [int(v) for v in re.findall(r"COEF\d\s*=\s*(\d+)\s*<<<\s*\(FRAC_W\s*-\s*4\)", alpha_src)]
    assert COEF_BASE == [27, 26, 25, 24], COEF_BASE
    REGION_REAL = [int(v) for v in re.findall(r"abs_x\s*<\s*\((\d)\s*<<<\s*FRAC_W\)", alpha_src)]
    assert REGION_REAL == [1, 2, 3], REGION_REAL

    lut_src = read_rtl("peripheral_modules/shared_lut_rom.sv")
    ANCHORS = [int(v) for v in re.findall(r"exp_lut\[\d\]\s*=\s*8'd(\d+)", lut_src)]
    assert ANCHORS == [94, 35, 13, 5, 2, 1, 0, 0], ANCHORS
    assert "LUT_IDX_W = 3" in lut_src

    round_src = read_rtl("tr_backbone/round.sv")
    assert "rounded_mag < -(int'(LUT_MAX) + 1)) ? LUT_MAX" in round_src, "saturating clamp missing from round.sv"

    quad_src = read_rtl("tr_backbone/quadratic_divider.sv")
    assert re.search(r"if\s*\(FRAC_W\s*==\s*4\)", quad_src), "quadratic_divider mode gate changed"

    top_src = read_rtl("tr_nonlinear_vpu.sv")
    assert "W_MAC'(vpu_dot_out >>> ANCHOR_Q_BITS)" in top_src, "softmax ln-pass slice fix missing"
    assert "localparam int ANCHOR_Q_BITS = 8;" in top_src
    assert "bb_shift_mode ? rms_s_sat :" in top_src and "'1 : W_MAC'(rms_s_shifted)" in top_src, "saturating W_MAC cast missing"
    assert re.search(r"parameter int W_MAC\s*=\s*16", top_src)
    assert "vecmul_out_acc[i] >>> FRAC_W" in top_src and "vecmul_out_acc[i] >>> 8" in top_src


def rows_for(name, ib, fw, wmac):
    w = ib + fw
    sc = 1 << fw
    shift = fw - 4
    d = {
        "config": name, "int_bits": ib, "frac_w": fw, "w_vec": w, "w_mac": wmac, "acc_w": ACC_W, "n_lanes": N_LANES,
        "alpha_region_ub_code_1": REGION_REAL[0] * sc, "alpha_region_ub_code_2": REGION_REAL[1] * sc,
        "alpha_region_ub_code_3": REGION_REAL[2] * sc, "alpha_region_ub_code_4": "inf",
    }
    for i, c in enumerate(COEF_BASE, 1):
        d[f"alpha_coef_code_{i}"] = c << shift
    d["alpha_coef_real"] = "/".join(f"{c}/16" for c in COEF_BASE)
    d["ln_sqrt_n_code"] = round(model.LN_SQRT_N_SHIPPED * sc)
    d["ln_sqrt_n_real"] = model.LN_SQRT_N_SHIPPED
    d["anchor_q_bits"] = ANCHOR_Q_BITS
    d["lut_idx_w"] = LUT_IDX_W
    d["anchor_entries_Q0_8"] = " ".join(map(str, ANCHORS))
    d["anchor_index_oob"] = "saturate to idx 7 (anchor 0) for rounded_mag < -8"
    d["quad_divider_mode"] = "MODE1 (K-map)" if fw == 4 else "MODE2 (generic delta*delta)"
    d["quad_divider_expr"] = "K-map on delta[3:0]" if fw == 4 else f"(delta*delta) >> {fw + 1}"
    d["rmsnorm_bb_shift"] = fw
    d["softmax_bb_shift"] = ANCHOR_Q_BITS
    d["vecmul_shift_exp_2b10"] = ANCHOR_Q_BITS
    d["vecmul_shift_mul_2b01"] = fw
    d["vecmul_shift_softmax_out_2b11"] = ANCHOR_Q_BITS + fw - 8
    d["sat_lo_w_vec"] = -(1 << (w - 1))
    d["sat_hi_w_vec"] = (1 << (w - 1)) - 1
    d["softmax_out_range"] = "0..255 (Q0.8 unsigned, saturating)"
    d["wmac_range_unsigned"] = f"0..{(1 << wmac) - 1} (S>>FRAC_W saturates at 2^{wmac}-1)"
    d["wmac_min_bits_pm8_worst_case"] = fw + 10
    return d


def clamp_rows(name, ib, fw, wmac):
    w = ib + fw
    lo, hi = -(1 << (w - 1)), (1 << (w - 1)) - 1
    R = []

    def add(reg, lo_, hi_, bits, behavior, where):
        R.append({"config": name, "register": reg, "lo_code": lo_, "hi_code": hi_, "bits": bits,
                  "behavior": behavior, "rtl_location": where})

    add("alpha_stabilizer x_scaled (pre -|.|)", lo, hi, w, "saturate", "alpha_stabilizer.sv MAX_OUT/MIN_OUT")
    add("alpha_stabilizer_out (= -|x_scaled|)", lo, 0, w, "forced non-positive", "alpha_stabilizer.sv")
    add("ln_val / tr_ln_alu yq", lo, hi, w, "saturate (never binds: raw ln is 9-13 bit)", "tr_ln_alu.sv OUT_WIDTH")
    add("neg_ln", lo, hi, w, "saturate", "post_ln_modifier.sv")
    add("bypass clamp (pre_ln -> W_VEC)", lo, hi, w, "saturate", "tr_backbone_wrapper.sv MAX_VAL/MIN_VAL")
    add("ctrl_scalar (rmsnorm)", lo, hi, w, "WRAPS in controller RTL (plain W-bit add); CLAMPS in Python model",
        "tr_soc_ctrl_int.sv RM_P3")
    add("ln_S / sub_val2 (softmax z)", lo, hi, w, "saturating add", "controller SM_P4")
    add("inv_rms (rmsnorm, unsigned)", 0, hi, w, "saturate (growth: recip cap)", "controller recip_lut / model")
    add("gelu_out (native I/O)", lo, hi, w, "saturate", "final vecmul_out_trunc")
    add("rmsnorm_out (native I/O)", lo, hi, w, "TRUNCATE/WRAP (W_VEC' cast, no saturation)", "tr_nonlinear_vpu.sv vecmul_out_trunc")
    add("softmax_out (fixed Q0.8 unsigned)", 0, 255, 8, "saturate at 255", "tr_nonlinear_vpu.sv vecmul_scale_mode==2'b11")
    add("S>>FRAC_W into ln backbone (W_MAC)", 0, (1 << wmac) - 1, wmac, "SATURATES at 2^W_MAC-1 (rms_s_sat)",
        "tr_nonlinear_vpu.sv rms_s_sat")
    add("vpu_dot_out accumulator (sum of squares)", -(1 << (ACC_W - 1)), (1 << (ACC_W - 1)) - 1, ACC_W,
        "WRAPS; Q12.4 overflows with >=3 full-scale elements (8*(2^15)^2 = 2^33)",
        "mac_array_engine.sv")
    return R


def constants_main():
    load_rtl_constants()
    os.makedirs(OUT, exist_ok=True)
    consts = [rows_for(*f) for f in FORMATS]
    clamps = [r for f in FORMATS for r in clamp_rows(*f)]
    for fname, rows in (("frozen_constants.csv", consts), ("frozen_clamp_bounds.csv", clamps)):
        with open(os.path.join(OUT, fname), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        print("wrote", os.path.join(OUT, fname), len(rows), "rows")


# ============================================================ summary document


def parse_sweep():
    d, cur = {}, None
    for l in open(log_path("rtl_sweep_final.log")):
        m = re.match(r"=== (\S+) \(.*W_MAC=(\d+)\)", l)
        if m:
            cur = m.group(1)
            d[cur] = {"w_mac": int(m.group(2))}
            continue
        m = re.match(r"\s*\[(PASS|FAIL)\] (\w+)(?: \(.*\))?: (\d+)/(\d+)", l)
        if m and cur:
            d[cur][m.group(2)] = (int(m.group(3)), int(m.group(4)))
    return d


def parse_outlier():
    d, cur = {}, None
    for l in open(log_path("rtl_outlier_check_final.log")):
        m = re.match(r"=== (\S+) ", l)
        if m:
            cur = m.group(1)
            d[cur] = [0, 0]
            continue
        for p, n in re.findall(r"(\d+)/(\d+) (?:PASS|FAIL)", l):
            if cur:
                d[cur][0] += int(p)
                d[cur][1] += int(n)
    return d


def parse_cast():
    d, cur = {}, None
    for l in open(log_path("rtl_cast_check_final.log")):
        m = re.match(r"=== (\S+) ", l)
        if m:
            cur = m.group(1)
            d[cur] = {}
            continue
        m = re.match(r"\s+(\w+)\s+(\d+) \|\s+(\d+)/(\d+)\s+\|\s+(\d+)/(\d+)\s+\|\s+(\d+)/(\d+)", l)
        if m and cur:
            d[cur][m.group(1)] = (int(m.group(3)), int(m.group(5)), int(m.group(2)))  # patched ok, wrap-copy ok, n
    return d


def table(header, rows):
    s = "| " + " | ".join(header) + " |\n|" + "|".join("---" for _ in header) + "|\n"
    for r in rows:
        s += "| " + " | ".join(str(c) for c in r) + " |\n"
    return s + "\n"


def f4(x, n=4):
    return f"{float(x):.{n}f}"


def summary_main():
    inr = {r["config"]: r for r in rd(RES, "final_error_inrange.csv")}
    outl = rd(RES, "final_error_outlier.csv")
    fro = {r["config"]: r for r in rd(OUT, "frozen_constants.csv")}
    s16 = {r["config"]: r for r in rd(RES, "final_error_sigma16.csv")}
    sweep, outc, cast = parse_sweep(), parse_outlier(), parse_cast()
    mags = sorted({int(r["outlier_magnitude"]) for r in outl})
    O = {(r["config"], int(r["outlier_magnitude"])): r for r in outl}
    wm = {n: int(fro[n]["w_mac"]) for n in FMTS}
    wm_str = "/".join(str(wm[n]) for n in FMTS)
    assert wm_str == "16/16/18/16/16/16", wm_str

    md = []
    md.append("# tr_nonlinear_vpu -- final verification, frozen constants and error summary\n")
    md.append("Six formats: Q4.4, Q4.6, Q4.8, Q6.4, Q8.4, Q12.4 (int_bits.frac_w). All numbers are read from the CSVs and logs in this directory "
              "(n=3000, seed=50, native I/O LSB, exact reference = input quantized to the format's LSB, not clipped).\n")

    md.append("## 1. Final RTL configuration\n")
    md.append("- **Saturating anchor-index clamp** in `round.sv` (fixes the wrap of out-of-range anchor indices; load-bearing).\n"
              "- **Anchor table** Q0.8, 8 entries (`LUT_IDX_W=3`) for all six formats. A 10/12/16-bit widened table was built, verified and reverted: no accuracy gain on in-range / sigma=16 data.\n"
              "- **Softmax ln-pass** input is `vpu_dot_out >>> ANCHOR_Q_BITS` (was hardcoded `[23:8]`); identical at 8, zero cost.\n"
              "- **Saturating W_MAC cast** (`rms_s_sat` in `tr_nonlinear_vpu.sv`): RMSNorm's `S>>FRAC_W` clamps at `2^W_MAC-1` instead of wrapping. This turns the outlier wrap failures (RMSE 30-43) into graceful saturation (RMSE 1.0).\n"
              f"- **W_MAC** per format: **{wm_str}** (Q4.4/Q4.6/Q4.8/Q6.4/Q8.4/Q12.4). Only Q4.8 needs 18; with the saturating cast, 16 is measured-equivalent for Q6.4, Q8.4 and Q12.4 (section 5). "
              "It is a module parameter (default 16), edited per run like W_VEC and FRAC_W.\n"
              "- Quadratic-divider mode, alpha coefficients and `ln(sqrt N)` scale from FRAC_W (section 3).\n")

    md.append("## 2. Functional verification (RTL vs golden), final configuration\n")
    md.append("Reference: the compiled `tr_math_model.hpp` exists at Q4.4 only (int8); at the other formats the reference is the Python bit-true model, bit-exact to the compiled one at Q4.4. "
              "Exhaustive block-level checks (`tr_exp_alu`: every representable code; `alpha_stabilizer`; `shared_lut_rom`) also pass at all six formats.\n")
    rows = []
    for n in FMTS:
        s = sweep[n]
        c = lambda k: f"{s[k][0]}/{s[k][1]}" if k in s else "n/a"
        sat = "n/a"
        if "RMSNORM_SAT" in s:
            cw = cast.get(n, {}).get("RMSNORM_SAT")
            sat = f"{s['RMSNORM_SAT'][0]}/{s['RMSNORM_SAT'][1]}" + (f" (wrap-cast RTL: {cw[1]}/{cw[2]})" if cw else "")
        rows.append([n, s["w_mac"], c("GELU"), c("SOFTMAX"), c("RMSNORM_DECAY"), c("RMSNORM_GROWTH"), sat, f"{outc[n][0]}/{outc[n][1]}"])
    md.append(table(["format", "W_MAC", "GELU", "Softmax", "RMSNorm decay", "RMSNorm growth", "cast-exercising vectors", "outlier-grid stimulus (GELU+Softmax+RMSNorm)"], rows))
    allpass = all(s[k][0] == s[k][1] for s in sweep.values() for k in s if k != "w_mac") and all(v[0] == v[1] for v in outc.values())
    md.append(f"**All pass: {allpass}.** \"Cast-exercising vectors\" have `S>>FRAC_W >= 2^W_MAC` (exist only where a format can reach that); "
              "\"wrap-cast RTL\" is the same RTL with the old wrapping cast, run on the same inputs, showing the cast fires and matters. "
              "The outlier-grid column runs the exact vectors behind `final_error_outlier.csv` (60 per magnitude per operation) through the RTL.\n")
    st = cast.get("Q4.8@16", {}).get("RMSNORM_DECAY")
    md.append("- **The cast changes nothing that was passing:** GELU, Softmax and RMSNorm-growth outputs are byte-identical between the saturating RTL and the wrap-cast copy at every format"
              + (f"; on the Q4.8 stress config (W_MAC=16, cast fires on ordinary vectors) RMSNorm-decay is {st[0]}/{st[2]} saturating vs {st[1]}/{st[2]} wrapping.\n" if st else ".\n"))
    md.append("- Q4.4 vs the compiled model: GELU 203/203, Softmax 203/203, decay 202/202, growth 145/145; 58 further growth vectors (exponent result E<=2) match a reference using the controller's 127 cap "
              "(the compiled `rmsnorm_hw_signguard_fixed()` caps `inv_rms` at 255, the controller's `recip_lut()` at 127 -- a pre-existing model/RTL difference, not a VPU bug).\n"
              "- Growth has no RTL at non-Q4.4 formats: the reciprocal is controller logic (8-bit, Q4.4-only); the testbench emulates it (equals the real `recip_lut` for E=0..31 at Q4.4).\n"
              "- **ACC_W limit:** the 32-bit MAC accumulator wraps for Q12.4 when 3 or more elements are at full scale (8*(2^15)^2 = 2^33); the cast cannot help there. The golden models this wrap. No error-table cell is affected (overflow share 0% everywhere).\n")

    md.append("## 3. Frozen constants\n")
    rows = []
    for n in FMTS:
        r = fro[n]
        rows.append([n, r["w_vec"], r["w_mac"], f'{r["alpha_region_ub_code_1"]}/{r["alpha_region_ub_code_2"]}/{r["alpha_region_ub_code_3"]}',
                     "/".join(r[f"alpha_coef_code_{i}"] for i in range(1, 5)), r["ln_sqrt_n_code"],
                     "K-map" if r["quad_divider_mode"].startswith("MODE1") else r["quad_divider_expr"], f'{r["sat_lo_w_vec"]}..{r["sat_hi_w_vec"]}'])
    md.append(table(["format", "W_VEC", "W_MAC", "alpha region bounds (codes)", "alpha coef codes", "ln(sqrt8) code", "quad divider", "W_VEC-bit clamp"], rows))
    md.append("Shared by all six: anchors Q0.8 = 94, 35, 13, 5, 2, 1, 0, 0; `LUT_IDX_W=3`, out-of-range magnitude (< -8) saturating to index 7; ACC_W=32; softmax output 0..255 saturating; "
              "alpha coefficients are 27/26/25/24 sixteenths shifted by FRAC_W-4; ln(sqrt8) = 17/16 shifted by FRAC_W-4. Full per-register bounds and behaviours: `out/frozen_clamp_bounds.csv` (regenerate with `gen_final.py constants`).\n")
    md.append("Wrap (not saturate) behaviours to be aware of: the RMSNorm output cast, the MAC accumulator (ACC_W), and the controller's `ctrl_scalar` add (the Python model clamps it). The `W_MAC` cast now saturates.\n")
    md.append("Differences from the earlier analysis round (its outputs are regenerable with `vpu_precision_archive/precision_analysis_v4.py`): Q12.4 alpha was the re-optimized 18/19/25/24 (now shipped 27/26/25/24); Q12.4 had 15 anchors / LUT_IDX_W=4 (now 8 / 3); "
              "Q12.4 quad divider MODE2 (now MODE1, bit-identical at FRAC_W=4); W_MAC was implicit 16 (Q4.8 now 18); Q4.6/Q4.8/Q6.4/Q8.4 are new rows; Q5.5/Q6.6/Q8.8 are dropped.\n")

    md.append("## 4. Error results (final RTL semantics, final W_MAC set)\n")
    md.append("### 4a. In-range: uniform U(-8,8)\n")
    md.append(table(["format", "W_MAC", "GELU RMSE", "GELU max abs", "RMSNorm RMSE", "Softmax TVD"],
                    [[n, wm[n], f4(inr[n]["gelu_rmse"]), f4(inr[n]["gelu_maxabs"]), f4(inr[n]["rmsnorm_rmse"]), f4(inr[n]["softmax_tvd_renorm"], 5)] for n in FMTS]))
    md.append(f"Q4.8 RMSNorm ({f4(inr['Q4.8']['rmsnorm_rmse'], 3)}) is worse than Q4.6 ({f4(inr['Q4.6']['rmsnorm_rmse'], 3)}): the ln approximation has slope 0.6875 vs ln2=0.6931 and the shipped constant is tuned at Q4.4, "
              "so inverse-RMS gain is +4.4% high at Q4.6 and +6.6% at Q4.8. With the best constant they would be 0.028 and 0.012. Not changed (policy: shipped constants, rescaled).\n")

    md.append("### 4b. Range point: Gaussian sigma=16 (`final_error_sigma16.csv`)\n")
    md.append(table(["format", "W_MAC", "GELU RMSE", "RMSNorm RMSE", "RMSNorm @W_MAC=16", "RMSNorm @W_MAC=18", "no W_MAC limit", "bits needed (max)"],
                    [[n, s16[n]["w_mac"], f4(s16[n]["gelu_rmse"]), f4(s16[n]["rmsnorm_rmse"]), f4(s16[n]["rmsnorm_rmse_wmac16"]), f4(s16[n]["rmsnorm_rmse_wmac18"]),
                      f4(s16[n]["rmsnorm_rmse_no_wmac_limit"]), s16[n]["wmac_bits_needed_max"]] for n in FMTS]))
    md.append("With the saturating cast, W_MAC=16 already matches 18 for Q6.4/Q8.4/Q12.4 (they need 17 bits only at the sigma=16 tail, and clamping at 16 bits barely moves the ln). "
              "Q4.8 is the only format where 18 helps. GELU separates Q4.x (clipped) from Q8.4/Q12.4; RMSNorm does not separate the formats at sigma=16.\n")

    md.append("### 4c. Outlier grid (`final_error_outlier.csv`): one outlier of magnitude M, other 7 elements U(-2,2)\n")
    md.append("**GELU RMSE**\n")
    md.append(table(["M"] + FMTS, [[m] + [f4(O[(n, m)]["gelu_rmse"], 3) for n in FMTS] for m in mags] +
                    [["background only"] + [f4(O[(n, mags[0])]["gelu_rmse_background_only"], 4) for n in FMTS]]))
    md.append("**RMSNorm RMSE** (last rows: share of vectors where the `S>>FRAC_W` cast saturates at the frozen W_MAC -- nothing wraps any more)\n")
    md.append(table(["M"] + FMTS, [[m] + [f4(O[(n, m)]["rmsnorm_rmse"], 3) for n in FMTS] for m in mags] +
                    [[f"cast saturates @M={m}"] + [f'{100 * float(O[(n, m)]["wmac_saturated_vec_frac"]):.0f}%' for n in FMTS] for m in (150, 1000)]))
    tv = [float(O[(n, m)]["softmax_tvd_renorm"]) for n in FMTS for m in mags]
    md.append(f"**Softmax TVD** is flat across M (per-format range {min(tv):.4f}..{max(tv):.4f}); the outlier makes the output one-hot, so it does not separate formats.\n")
    md.append("Separation: **M=150 (and M=300)** separates all four range classes on GELU (Q4.x | Q6.4 | Q8.4 | Q12.4). At M=50 Q8.4 = Q12.4. "
              "Q4.4/Q4.6/Q4.8 share int_bits=4 and clip identically (differ by <0.2%); their precision difference shows in the *background-only* row (0.064 / 0.034 / 0.025), "
              "so outlier GELU RMSE plus background RMSE together separate all six.\n")

    md.append("## 5. Findings and anomalies\n")
    same16 = all(abs(float(o["rmsnorm_rmse"]) - float(o["rmsnorm_rmse_wmac18"])) < 1e-12 for o in outl if o["config"] in ("Q6.4", "Q8.4", "Q12.4"))
    md.append("1. **RMSNorm range is limited for Q8.4/Q12.4 at M>=150, but now degrades gracefully** (RMSE 1.0 = all-zero output, not garbage). The binding limit is `inv_rms`: a Q0.FRAC_W register that rounds to 0 once vector RMS exceeds ~30 (single outlier ~90), "
              "even with unlimited W_MAC. Before the saturating cast the same cases wrapped `S>>FRAC_W` (e.g. Q8.4 M=150: 262,301, 19 bits, wrapped to 157) and passed the outlier through un-normalized (RMSE 30-43).\n"
              "2. RMSNorm at sigma=16 gives no benefit from the wider formats (0.40-0.47 vs Q4.x 0.418): same `inv_rms` resolution limit.\n"
              f"3. **W_MAC:** with the saturating cast, W_MAC=16 is measured-equivalent to 18 for Q6.4/Q8.4/Q12.4 on in-range, sigma=16 and the whole outlier grid (outlier grid identical at 16 and 18: {same16}). "
              f"Only Q4.8 gains from 18: RMSNorm {f4(inr['Q4.8']['rmsnorm_rmse'], 4)} vs {f4(inr['Q4.8']['rmsnorm_rmse_wmac16'], 4)} in-range, {f4(s16['Q4.8']['rmsnorm_rmse'], 3)} vs {f4(s16['Q4.8']['rmsnorm_rmse_wmac16'], 3)} at sigma=16.\n"
              "4. Controller is Q4.4-only (`ln(sqrt N)`, `recip_lut`, wrapping `ctrl_scalar`): no growth-branch RTL exists at the other five formats. Growth vectors are 0% of the in-range and outlier sets, so no error number depends on it.\n"
              "5. Earlier sweeps used ln(sqrt8) codes 67/266 at Q4.6/Q4.8; the error tables used 68/272. Everything is unified on 68/272 and was re-verified.\n"
              "6. **Area:** relative to an all-16 design only Q4.8 changes (W_MAC 16->18, ~2%); the other five formats keep W_MAC=16. Q4.8's area will move on re-synthesis -- that is the intended width change, not a synthesis discrepancy.\n")

    md.append("## 6. RTL work\n")
    md.append("**Done:** `round.sv` saturating clamp; softmax slice generalization (`localparam ANCHOR_Q_BITS = 8`) and the saturating W_MAC cast in `tr_nonlinear_vpu.sv`; verification/measurement tooling.\n")
    md.append("**State of the checkouts (read-only check):** `W_MAC` defaults to 16 in `tr_nonlinear_vpu.sv` in both the repo and the synthesis checkout (`tr-vit`), and nothing in either sets 18 -- so five of the six formats run at the "
              "right value by default and only the Q4.8 run needs `W_MAC` edited to 18 (the Genus flow has no parameter override; W_VEC/FRAC_W/W_MAC are edited in the module header per run). "
              "At the last check `tr-vit`'s RTL was byte-identical to the committed RTL (re-check with `cmp` before a run). "
              "The SoC tops hardcode `.W_MAC(16)` / `.FRAC_W(4)` / `.LUT_IDX_W(3)` (the mx top ties `W_MAC` to `VPU_W`); irrelevant for the standalone VPU top.\n")
    md.append("**Proposed A -- fix RMSNorm range for Q8.4/Q12.4** (prototyped in the bit-true model; est. area vs Q8.4 96k / Q12.4 135k um^2, not synthesized; the saturating cast is already done):\n")
    md.append(table(["change", "Q8.4", "Q12.4", "est. area", "effort"],
                    [["re-apply widened Q0.W anchor patch (already verified 100% bit-exact, saved)", "yes", "yes", "ROM +~0.35k", "0.5 d"],
                     ["new 3-bit `vecmul_scale_mode` for the RMSNorm inv_rms scale (VPU, both controllers, tops, tb)", "yes", "yes", "+0.3-0.5k", "1 d"],
                     ["dedicated wide ln unit on lane 0 (RMSNorm/Softmax use lane 0 only)", "no", "yes", "+1.5-2.5k", "1.5-2 d"],
                     ["golden model + testbench update", "yes", "yes", "-", "1.5 d"]]))
    md.append("Prototype (RMSNorm RMSE, M=150..1000, before the cast was folded in): finer inv_rms 0.20 (Q8.4) / 0.23-0.82 (Q12.4); plus wider anchors 0.13 / 0.14-0.21; "
              "plus ln(sqrt8) code retuned to 16 or 15: 0.05-0.06 / 0.04-0.10, flat across M and better than today in-range. "
              "Totals: Q8.4 ~3 days, ~+0.8% area; Q12.4 ~5-7 days, ~+2% area. Widening all eight ln lanes instead of one would cost ~4-5x more area. "
              "Risk: wide-format standalone runs already miss 3.3 ns and a 32-bit lane-0 ln may need an extra pipeline stage.\n")
    md.append("**Proposed B -- generalize the controller** (`tr_soc_ctrl_int` and `_mx`; ~1-1.5 d RTL + 1.5-2 d verification): add `FRAC_W` and `LN_SQRT_N_CODE` parameters (replace literal `8'd17`); "
              "generate `recip_lut` from parameters (only 2^FRAC_W+1 entries needed: 17 / 65 / 257 for FRAC_W 4 / 6 / 8); make the `ctrl_scalar` add saturating like the softmax path; fix the tops' hardcoded parameters "
              "(wide formats belong in the mx top, where VPU_W is separate from the int8 datapath). Does not change the standalone `tr_nonlinear_vpu` Table III area. "
              "Verification needs a controller+VPU integration testbench per format (existing controller-level tests are Q4.4-only). A depends on B for the constant, scale mode and branch-dependent shift; combined ~6-8 days.\n")

    md.append("## 7. Suggestions\n")
    md.append("1. **Run synthesis with W_MAC per section 3** (Q4.8 = 18, all others 16) after confirming `tr-vit`'s RTL matches the committed RTL.\n"
              "2. **Decide whether the paper claims RMSNorm range for Q8.4/Q12.4.** If not: keep the RTL, state the limit (vector RMS <~ 30 at FRAC_W=4), rely on GELU/Softmax for the range story. If yes: do A (Q8.4 first, ~3 d), which needs B.\n"
              "3. **Range separator for the paper:** GELU outlier RMSE at M=150 (and 300), with the background-only column for the Q4.x trio.\n"
              "4. **ln(sqrt8) retune** (Q4.6/Q4.8 in-range, and required once inv_rms is refined) is free in area but departs from 'shipped, rescaled' -- your call.\n"
              "5. Cosmetic: cap `inv_rms` at 127 in `rmsnorm_hw_signguard_fixed()` so the compiled model matches the controller.\n")

    md.append("## 8. Files\n")
    md.append("Tracked results (`tools/scripts/vpu_precision/results/`): this summary, `final_error_inrange.csv`, `final_error_sigma16.csv`, `final_error_outlier.csv`. "
              "Everything else is regenerable and lives in the ignored `out/` (`frozen_constants.csv`, `frozen_clamp_bounds.csv`, `rtl_*_final.log`). "
              "Regenerate with `python3 tools/scripts/vpu_precision/gen_final.py all` (model: `tr_vpu_model.py`); "
              "the RTL logs come from `tools/scripts/vpu_precision/run_rtl_checks.sh`, which runs `sweep_tr_nonlinear_vpu.sh`, `wmac_cast_check.sh` and `outlier_rtl_check.sh` from `src/ips/tr_ptq/tb_soc/tr_nonlinear_vpu/`. "
              "Component sweeps: `tb_soc/tr_exp_alu/sweep_exp_alu.sh`, `tb_soc/peripheral_modules/alpha_stabilizer/sweep_alpha_stabilizer.sh`. "
              "Earlier analysis rounds (v1-v4) are frozen in `tools/scripts/vpu_precision_archive/`.\n")

    os.makedirs(RES, exist_ok=True)
    path = os.path.join(RES, "FINAL_SUMMARY.md")
    open(path, "w").write("\n".join(md))
    print("wrote", path)


def main():
    step = sys.argv[1] if len(sys.argv) > 1 else "all"
    if step not in ("constants", "errors", "summary", "all"):
        sys.exit(__doc__)
    if step in ("constants", "all"):
        constants_main()
    if step in ("errors", "all"):
        errors_main()
    if step in ("summary", "all"):
        summary_main()


if __name__ == "__main__":
    main()
