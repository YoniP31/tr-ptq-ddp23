# tr_nonlinear_vpu -- final verification, frozen constants and error summary

Six formats: Q4.4, Q4.6, Q4.8, Q6.4, Q8.4, Q12.4 (int_bits.frac_w). All numbers are read from the CSVs and logs in this directory (n=3000, seed=50, native I/O LSB, exact reference = input quantized to the format's LSB, not clipped).

## 1. Final RTL configuration

- **Saturating anchor-index clamp** in `round.sv` (fixes the wrap of out-of-range anchor indices; load-bearing).
- **Anchor table** Q0.8, 8 entries (`LUT_IDX_W=3`) for all six formats. A 10/12/16-bit widened table was built, verified and reverted: no accuracy gain on in-range / sigma=16 data.
- **Softmax ln-pass** input is `vpu_dot_out >>> ANCHOR_Q_BITS` (was hardcoded `[23:8]`); identical at 8, zero cost.
- **Saturating W_MAC cast** (`rms_s_sat` in `tr_nonlinear_vpu.sv`): RMSNorm's `S>>FRAC_W` clamps at `2^W_MAC-1` instead of wrapping. This turns the outlier wrap failures (RMSE 30-43) into graceful saturation (RMSE 1.0).
- **W_MAC** per format: **16/16/18/16/16/16** (Q4.4/Q4.6/Q4.8/Q6.4/Q8.4/Q12.4). Only Q4.8 needs 18; with the saturating cast, 16 is measured-equivalent for Q6.4, Q8.4 and Q12.4 (section 5). It is a module parameter (default 16), edited per run like W_VEC and FRAC_W.
- Quadratic-divider mode, alpha coefficients and `ln(sqrt N)` scale from FRAC_W (section 3).

## 2. Functional verification (RTL vs golden), final configuration

Reference: the compiled `tr_math_model.hpp` exists at Q4.4 only (int8); at the other formats the reference is the Python bit-true model, bit-exact to the compiled one at Q4.4. Exhaustive block-level checks (`tr_exp_alu`: every representable code; `alpha_stabilizer`; `shared_lut_rom`) also pass at all six formats.

| format | W_MAC | GELU | Softmax | RMSNorm decay | RMSNorm growth | cast-exercising vectors | outlier-grid stimulus (GELU+Softmax+RMSNorm) |
|---|---|---|---|---|---|---|---|
| Q4.4 | 16 | 203/203 | 203/203 | 202/202 | 203/203 | n/a | 900/900 |
| Q4.6 | 16 | 203/203 | 203/203 | 202/202 | 203/203 | n/a | 900/900 |
| Q4.8 | 18 | 203/203 | 203/203 | 202/202 | 203/203 | n/a | 900/900 |
| Q6.4 | 16 | 203/203 | 203/203 | 202/202 | 203/203 | n/a | 900/900 |
| Q8.4 | 16 | 203/203 | 203/203 | 202/202 | 203/203 | 100/100 (wrap-cast RTL: 47/100) | 900/900 |
| Q12.4 | 16 | 203/203 | 203/203 | 201/201 | 203/203 | 100/100 (wrap-cast RTL: 46/100) | 900/900 |


**All pass: True.** "Cast-exercising vectors" have `S>>FRAC_W >= 2^W_MAC` (exist only where a format can reach that); "wrap-cast RTL" is the same RTL with the old wrapping cast, run on the same inputs, showing the cast fires and matters. The outlier-grid column runs the exact vectors behind `final_error_outlier.csv` (60 per magnitude per operation) through the RTL.

- **The cast changes nothing that was passing:** GELU, Softmax and RMSNorm-growth outputs are byte-identical between the saturating RTL and the wrap-cast copy at every format; on the Q4.8 stress config (W_MAC=16, cast fires on ordinary vectors) RMSNorm-decay is 202/202 saturating vs 186/202 wrapping.

- Q4.4 vs the compiled model: GELU 203/203, Softmax 203/203, decay 202/202, growth 145/145; 58 further growth vectors (exponent result E<=2) match a reference using the controller's 127 cap (the compiled `rmsnorm_hw_signguard_fixed()` caps `inv_rms` at 255, the controller's `recip_lut()` at 127 -- a pre-existing model/RTL difference, not a VPU bug).
- Growth has no RTL at non-Q4.4 formats: the reciprocal is controller logic (8-bit, Q4.4-only); the testbench emulates it (equals the real `recip_lut` for E=0..31 at Q4.4).
- **ACC_W limit:** the 32-bit MAC accumulator wraps for Q12.4 when 3 or more elements are at full scale (8*(2^15)^2 = 2^33); the cast cannot help there. The golden models this wrap. No error-table cell is affected (overflow share 0% everywhere).

## 3. Frozen constants

| format | W_VEC | W_MAC | alpha region bounds (codes) | alpha coef codes | ln(sqrt8) code | quad divider | W_VEC-bit clamp |
|---|---|---|---|---|---|---|---|
| Q4.4 | 8 | 16 | 16/32/48 | 27/26/25/24 | 17 | K-map | -128..127 |
| Q4.6 | 10 | 16 | 64/128/192 | 108/104/100/96 | 68 | (delta*delta) >> 7 | -512..511 |
| Q4.8 | 12 | 18 | 256/512/768 | 432/416/400/384 | 272 | (delta*delta) >> 9 | -2048..2047 |
| Q6.4 | 10 | 16 | 16/32/48 | 27/26/25/24 | 17 | K-map | -512..511 |
| Q8.4 | 12 | 16 | 16/32/48 | 27/26/25/24 | 17 | K-map | -2048..2047 |
| Q12.4 | 16 | 16 | 16/32/48 | 27/26/25/24 | 17 | K-map | -32768..32767 |


Shared by all six: anchors Q0.8 = 94, 35, 13, 5, 2, 1, 0, 0; `LUT_IDX_W=3`, out-of-range magnitude (< -8) saturating to index 7; ACC_W=32; softmax output 0..255 saturating; alpha coefficients are 27/26/25/24 sixteenths shifted by FRAC_W-4; ln(sqrt8) = 17/16 shifted by FRAC_W-4. Full per-register bounds and behaviours: `out/frozen_clamp_bounds.csv` (regenerate with `gen_final.py constants`).

Wrap (not saturate) behaviours to be aware of: the RMSNorm output cast, the MAC accumulator (ACC_W), and the controller's `ctrl_scalar` add (the Python model clamps it). The `W_MAC` cast now saturates.

Differences from the earlier analysis round (its outputs are regenerable with `vpu_precision_archive/precision_analysis_v4.py`): Q12.4 alpha was the re-optimized 18/19/25/24 (now shipped 27/26/25/24); Q12.4 had 15 anchors / LUT_IDX_W=4 (now 8 / 3); Q12.4 quad divider MODE2 (now MODE1, bit-identical at FRAC_W=4); W_MAC was implicit 16 (Q4.8 now 18); Q4.6/Q4.8/Q6.4/Q8.4 are new rows; Q5.5/Q6.6/Q8.8 are dropped.

## 4. Error results (final RTL semantics, final W_MAC set)

### 4a. In-range: uniform U(-8,8)

| format | W_MAC | GELU RMSE | GELU max abs | RMSNorm RMSE | Softmax TVD |
|---|---|---|---|---|---|
| Q4.4 | 16 | 0.0334 | 0.1243 | 0.1064 | 0.00587 |
| Q4.6 | 16 | 0.0177 | 0.0657 | 0.0540 | 0.00372 |
| Q4.8 | 18 | 0.0130 | 0.0457 | 0.0679 | 0.00376 |
| Q6.4 | 16 | 0.0333 | 0.1243 | 0.1063 | 0.00591 |
| Q8.4 | 16 | 0.0333 | 0.1243 | 0.1063 | 0.00591 |
| Q12.4 | 16 | 0.0333 | 0.1243 | 0.1063 | 0.00591 |


Q4.8 RMSNorm (0.068) is worse than Q4.6 (0.054): the ln approximation has slope 0.6875 vs ln2=0.6931 and the shipped constant is tuned at Q4.4, so inverse-RMS gain is +4.4% high at Q4.6 and +6.6% at Q4.8. With the best constant they would be 0.028 and 0.012. Not changed (policy: shipped constants, rescaled).

### 4b. Range point: Gaussian sigma=16 (`final_error_sigma16.csv`)

| format | W_MAC | GELU RMSE | RMSNorm RMSE | RMSNorm @W_MAC=16 | RMSNorm @W_MAC=18 | no W_MAC limit | bits needed (max) |
|---|---|---|---|---|---|---|---|
| Q4.4 | 16 | 7.2632 | 0.4179 | 0.4179 | 0.4179 | 0.4179 | 13 |
| Q4.6 | 16 | 7.2427 | 0.4179 | 0.4179 | 0.4179 | 0.4179 | 15 |
| Q4.8 | 18 | 7.2376 | 0.4299 | 0.5406 | 0.4299 | 0.4299 | 17 |
| Q6.4 | 16 | 1.1447 | 0.3966 | 0.3966 | 0.3966 | 0.3966 | 17 |
| Q8.4 | 16 | 0.0206 | 0.4704 | 0.4704 | 0.4704 | 0.4704 | 17 |
| Q12.4 | 16 | 0.0206 | 0.4704 | 0.4704 | 0.4704 | 0.4704 | 17 |


With the saturating cast, W_MAC=16 already matches 18 for Q6.4/Q8.4/Q12.4 (they need 17 bits only at the sigma=16 tail, and clamping at 16 bits barely moves the ln). Q4.8 is the only format where 18 helps. GELU separates Q4.x (clipped) from Q8.4/Q12.4; RMSNorm does not separate the formats at sigma=16.

### 4c. Outlier grid (`final_error_outlier.csv`): one outlier of magnitude M, other 7 elements U(-2,2)

**GELU RMSE**

| M | Q4.4 | Q4.6 | Q4.8 | Q6.4 | Q8.4 | Q12.4 |
|---|---|---|---|---|---|---|
| 50 | 10.561 | 10.549 | 10.546 | 4.536 | 0.060 | 0.060 |
| 150 | 35.669 | 35.657 | 35.654 | 29.643 | 5.540 | 0.060 |
| 300 | 73.331 | 73.320 | 73.317 | 67.305 | 43.202 | 0.060 |
| 600 | 148.656 | 148.644 | 148.641 | 142.630 | 118.526 | 0.060 |
| 1000 | 249.088 | 249.076 | 249.073 | 243.062 | 218.958 | 0.060 |
| background only | 0.0642 | 0.0338 | 0.0245 | 0.0642 | 0.0642 | 0.0642 |


**RMSNorm RMSE** (last rows: share of vectors where the `S>>FRAC_W` cast saturates at the frozen W_MAC -- nothing wraps any more)

| M | Q4.4 | Q4.6 | Q4.8 | Q6.4 | Q8.4 | Q12.4 |
|---|---|---|---|---|---|---|
| 50 | 0.305 | 0.314 | 0.312 | 0.304 | 0.111 | 0.111 |
| 150 | 0.343 | 0.354 | 0.353 | 0.309 | 1.000 | 1.000 |
| 300 | 0.352 | 0.364 | 0.363 | 0.310 | 1.000 | 1.000 |
| 600 | 0.357 | 0.369 | 0.368 | 0.311 | 1.000 | 1.000 |
| 1000 | 0.359 | 0.371 | 0.370 | 0.312 | 1.000 | 1.000 |
| cast saturates @M=150 | 0% | 0% | 0% | 0% | 100% | 100% |
| cast saturates @M=1000 | 0% | 0% | 0% | 0% | 100% | 100% |


**Softmax TVD** is flat across M (per-format range 0.0020..0.0042); the outlier makes the output one-hot, so it does not separate formats.

Separation: **M=150 (and M=300)** separates all four range classes on GELU (Q4.x | Q6.4 | Q8.4 | Q12.4). At M=50 Q8.4 = Q12.4. Q4.4/Q4.6/Q4.8 share int_bits=4 and clip identically (differ by <0.2%); their precision difference shows in the *background-only* row (0.064 / 0.034 / 0.025), so outlier GELU RMSE plus background RMSE together separate all six.

## 5. Findings and anomalies

1. **RMSNorm range is limited for Q8.4/Q12.4 at M>=150, but now degrades gracefully** (RMSE 1.0 = all-zero output, not garbage). The binding limit is `inv_rms`: a Q0.FRAC_W register that rounds to 0 once vector RMS exceeds ~30 (single outlier ~90), even with unlimited W_MAC. Before the saturating cast the same cases wrapped `S>>FRAC_W` (e.g. Q8.4 M=150: 262,301, 19 bits, wrapped to 157) and passed the outlier through un-normalized (RMSE 30-43).
2. RMSNorm at sigma=16 gives no benefit from the wider formats (0.40-0.47 vs Q4.x 0.418): same `inv_rms` resolution limit.
3. **W_MAC:** with the saturating cast, W_MAC=16 is measured-equivalent to 18 for Q6.4/Q8.4/Q12.4 on in-range, sigma=16 and the whole outlier grid (outlier grid identical at 16 and 18: True). Only Q4.8 gains from 18: RMSNorm 0.0679 vs 0.0703 in-range, 0.430 vs 0.541 at sigma=16.
4. Controller is Q4.4-only (`ln(sqrt N)`, `recip_lut`, wrapping `ctrl_scalar`): no growth-branch RTL exists at the other five formats. Growth vectors are 0% of the in-range and outlier sets, so no error number depends on it.
5. Earlier sweeps used ln(sqrt8) codes 67/266 at Q4.6/Q4.8; the error tables used 68/272. Everything is unified on 68/272 and was re-verified.
6. **Area:** relative to an all-16 design only Q4.8 changes (W_MAC 16->18, ~2%); the other five formats keep W_MAC=16. Q4.8's area will move on re-synthesis -- that is the intended width change, not a synthesis discrepancy.

## 6. RTL work

**Done:** `round.sv` saturating clamp; softmax slice generalization (`localparam ANCHOR_Q_BITS = 8`) and the saturating W_MAC cast in `tr_nonlinear_vpu.sv`; verification/measurement tooling.

**State of the checkouts (read-only check):** `W_MAC` defaults to 16 in `tr_nonlinear_vpu.sv` in both the repo and the synthesis checkout (`tr-vit`), and nothing in either sets 18 -- so five of the six formats run at the right value by default and only the Q4.8 run needs `W_MAC` edited to 18 (the Genus flow has no parameter override; W_VEC/FRAC_W/W_MAC are edited in the module header per run). At the last check `tr-vit`'s RTL was byte-identical to the committed RTL (re-check with `cmp` before a run). The SoC tops hardcode `.W_MAC(16)` / `.FRAC_W(4)` / `.LUT_IDX_W(3)` (the mx top ties `W_MAC` to `VPU_W`); irrelevant for the standalone VPU top.

**Proposed A -- fix RMSNorm range for Q8.4/Q12.4** (prototyped in the bit-true model; est. area vs Q8.4 96k / Q12.4 135k um^2, not synthesized; the saturating cast is already done):

| change | Q8.4 | Q12.4 | est. area | effort |
|---|---|---|---|---|
| re-apply widened Q0.W anchor patch (already verified 100% bit-exact, saved) | yes | yes | ROM +~0.35k | 0.5 d |
| new 3-bit `vecmul_scale_mode` for the RMSNorm inv_rms scale (VPU, both controllers, tops, tb) | yes | yes | +0.3-0.5k | 1 d |
| dedicated wide ln unit on lane 0 (RMSNorm/Softmax use lane 0 only) | no | yes | +1.5-2.5k | 1.5-2 d |
| golden model + testbench update | yes | yes | - | 1.5 d |


Prototype (RMSNorm RMSE, M=150..1000, before the cast was folded in): finer inv_rms 0.20 (Q8.4) / 0.23-0.82 (Q12.4); plus wider anchors 0.13 / 0.14-0.21; plus ln(sqrt8) code retuned to 16 or 15: 0.05-0.06 / 0.04-0.10, flat across M and better than today in-range. Totals: Q8.4 ~3 days, ~+0.8% area; Q12.4 ~5-7 days, ~+2% area. Widening all eight ln lanes instead of one would cost ~4-5x more area. Risk: wide-format standalone runs already miss 3.3 ns and a 32-bit lane-0 ln may need an extra pipeline stage.

**Proposed B -- generalize the controller** (`tr_soc_ctrl_int` and `_mx`; ~1-1.5 d RTL + 1.5-2 d verification): add `FRAC_W` and `LN_SQRT_N_CODE` parameters (replace literal `8'd17`); generate `recip_lut` from parameters (only 2^FRAC_W+1 entries needed: 17 / 65 / 257 for FRAC_W 4 / 6 / 8); make the `ctrl_scalar` add saturating like the softmax path; fix the tops' hardcoded parameters (wide formats belong in the mx top, where VPU_W is separate from the int8 datapath). Does not change the standalone `tr_nonlinear_vpu` Table III area. Verification needs a controller+VPU integration testbench per format (existing controller-level tests are Q4.4-only). A depends on B for the constant, scale mode and branch-dependent shift; combined ~6-8 days.

## 7. Suggestions

1. **Run synthesis with W_MAC per section 3** (Q4.8 = 18, all others 16) after confirming `tr-vit`'s RTL matches the committed RTL.
2. **Decide whether the paper claims RMSNorm range for Q8.4/Q12.4.** If not: keep the RTL, state the limit (vector RMS <~ 30 at FRAC_W=4), rely on GELU/Softmax for the range story. If yes: do A (Q8.4 first, ~3 d), which needs B.
3. **Range separator for the paper:** GELU outlier RMSE at M=150 (and 300), with the background-only column for the Q4.x trio.
4. **ln(sqrt8) retune** (Q4.6/Q4.8 in-range, and required once inv_rms is refined) is free in area but departs from 'shipped, rescaled' -- your call.
5. Cosmetic: cap `inv_rms` at 127 in `rmsnorm_hw_signguard_fixed()` so the compiled model matches the controller.

## 8. Files

Tracked results (`tools/scripts/vpu_precision/results/`): this summary, `final_error_inrange.csv`, `final_error_sigma16.csv`, `final_error_outlier.csv`. Everything else is regenerable and lives in the ignored `out/` (`frozen_constants.csv`, `frozen_clamp_bounds.csv`, `rtl_*_final.log`). Regenerate with `python3 tools/scripts/vpu_precision/gen_final.py all` (model: `tr_vpu_model.py`); the RTL logs come from `tools/scripts/vpu_precision/run_rtl_checks.sh`, which runs `sweep_tr_nonlinear_vpu.sh`, `wmac_cast_check.sh` and `outlier_rtl_check.sh` from `src/ips/tr_ptq/tb_soc/tr_nonlinear_vpu/`. Component sweeps: `tb_soc/tr_exp_alu/sweep_exp_alu.sh`, `tb_soc/peripheral_modules/alpha_stabilizer/sweep_alpha_stabilizer.sh`. Earlier analysis rounds (v1-v4) are frozen in `tools/scripts/vpu_precision_archive/`.
