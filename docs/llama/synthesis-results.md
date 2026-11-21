# Llama on the VPU: synthesis results

Scope: timing, area and power of the Llama RTL in 65 nm. Audience: RTL and physical-design engineers.
Status: `tr_soc_top_int` meets 3.3 ns for the three revisions compared here (`56c819e`; `d92ec11`: reciprocal-sqrt unit,
64-entry sigma, 12-bit RMSNorm / SwiGLU codes; `27b71b5`: the same arithmetic plus register load enables in the VPU so that Genus can clock-gate its pipeline registers). Flow, scripts and raw reports are in the TR-PTQ repository, branch
`tr-vpu_synthesis` (`README.md` there explains how to run).
Conditions: Cadence Genus 25.12, `ss_typical_max_0p90v_125c`, clock 3.3 ns. Areas are Genus
cell area in library units.

## Result

Top level `tr_soc_top_int`, three RTL versions at the same flow and constraint (`27b71b5` run on Nov 20 2026, default flow: clock gating inferred, 30% boundary delay):

| | `56c819e` | `d92ec11` | `27b71b5` |
|---|---|---|---|
| Timing | met in all groups, 0 violating paths | met in all groups, 0 violating paths | met in all groups, 0 violating paths |
| Critical path | `s1_vec_in` to `s1b_ln_y` (ln stage) | `u_vpu/u_vecmul/a_reg` to `prod_reg` (vec-mul), slack 0 ps; in2reg 0.2 ps, reg2out 1.2 ps | slack reg2reg 0.0, in2reg 0.3, in2out 1.1, reg2out 6.8 ps (path not extracted) |
| Cell area | 178,000 | 179,465 | 180,630 |
| Power (vectorless, default activity) | 33.3 mW | 34.0 mW | 34.4 mW |
| Sequential instances | 3,821 | 3,867 | 3,890 (3,843 flops, 47 clock-gate latches) |
| Leaf instances | n/a | 43,294 | 42,611 |
| Gated flops | n/a | n/a | 3,272 of 3,843 (85%), 47 clock-gating cells |

Area by block:

| Block | `56c819e` | `d92ec11` | Change | `27b71b5` | Change |
|---|---|---|---|---|---|
| `u_req` requantizer | 86,091 | 89,261 | +3,170 (same RTL; see below) | 89,082 | -179 |
| `u_vpu` | 46,706 | 46,126 | -580 (-1.2%) | 46,587 | +461 (+1.0%) |
| `u_dot` dot-product engine | 36,883 | 36,939 | +56 | 37,819 | +880 |
| `u_ctrl` | 4,942 | 4,335 | -607 (-12%) | 4,349 | +14 |
| `u_mm` | 1,415 | 1,415 | 0 | 1,401 | -14 |
| everything except `u_req` | 89,946 | 88,815 | **-1,131 (-1.3%)** | 90,156 | **+1,341 (+1.5%)** |

Inside the VPU:

| Block | `56c819e` | `d92ec11` | `27b71b5` |
|---|---|---|---|
| `vec_mul_array_engine` | 13,338 | 13,233 | 13,423 |
| `mac_array_engine` | 9,920 | 9,906 | 9,964 |
| `vecmul_out_cast` | 7,015 | 6,626 (12-bit output) | 6,599 |
| `tr_backbone_wrapper` (ln unit on lane 0) | 4,461 (1,063) | 4,559 (1,122) | 4,647 (1,169) |
| `piped_max` (20-bit, shared) | 2,346 | 2,355 | 2,420 |
| `sigma_rom` | 1,674 | 1,592 | 1,604 |
| `scalar_sub` | 1,052 | 1,029 | 994 |
| `recip_rom` | 617 | removed | removed |
| `rsq_unit` (reciprocal-sqrt unit) | - | 514 | 532 |
| `shared_lut_rom` | 125 | 134 | 127 |
| glue (muxes, registers, shifters) | about 6,200 | about 6,180 | about 6,280 |

`d92ec11` against `56c819e`: RMSNorm no longer goes through the ln arithmetic, the exp and the growth-branch reciprocal (one controller state,
`recip_rom` removed, the post-ln stage is a pass-through); a 2 x 32-entry 12-bit table indexed by the ln lane's leading-one position and
mantissa (`rsq_unit`, 1.1% of the VPU) gives the inverse rms; the RMSNorm and SwiGLU output codes are 12 bits wide and `vpu_data_out`
is widened accordingly. The whole path is +2.08% perplexity against exact (36 windows: baseline 25.526; 300 windows: baseline 22.846),
against +10.2% for `56c819e` (`docs/llama/accuracy-study.md`).

Things to take from the `d92ec11` run:
- The sigma table shrank from 256 to 64 entries (symmetric) but its area only from 1,674 to 1,592. A lookup costs its per-lane logic
  (eight lanes, each with the absolute value, the conditional subtract and a 6-input decode), not its table bits: 199 per lane against 209.
  Table size is not an area lever here; accuracy is unchanged within noise.
- The critical path moved from the ln stage to the vec-mul. Genus stops at zero slack, so neither run shows margin; the clock sweep is still open.
- The requantizer was 63,739 in a run where the VPU was failing timing, 86,091 in the first RTL and 89,261 here with the same RTL each time:
  once the critical path moves, the optimizer upsizes it. Compare areas only between runs that meet timing, and quote the change on the blocks
  that were modified (-1.3% without the requantizer), not the +0.8% of the total.
- `27b71b5` (VPU register load enables): the full SoC meets timing again but the VPU is not smaller in the SoC (46,587 against 46,126, +1.0%; the whole design +0.65%). Genus gates 85% of the SoC flops
  (47 clock-gating cells); why the area did not shrink was not analyzed (the VPU alone does shrink by 6% with gating). The benefit is in switching energy, which the vectorless power figure (34.4 mW against 34.0 mW) does not show:
  it assumes default activity, and the activity-based gated-against-ungated comparison is in `standalone-comparison.md` (VPU alone: energy per tile 0.29x to 0.44x with gating, area -6%).
- Against the paper-era design: the ISCAS VPU synthesized standalone at 42,612; the Llama VPU is 46,587 in the SoC (+9%), mostly the wider vec-mul and shared max.
- Software cost of the same dataflow: RMSNorm of one 8-element tile takes 15 cycles (energy pilot) against 23 for the paper's RMSNorm schedule.

## Q6.6 RMSNorm output code (`353d5e4`, Nov 21 2026)

The RMSNorm output code changed from Q5.7 to Q6.6 (`vecmul_out_cast` `RMS_SHIFT` 5 to 6, the same in `tr_rmsnorm` and `ibert_rmsnorm`; reason and accuracy in `accuracy-study.md`). `tr_soc_top_int` at the same flow and constraint as `27b71b5` (default flow, 30% boundary delay):

| | `27b71b5` | `353d5e4` |
|---|---|---|
| Timing | met, 0 violating paths | met, 0 violating paths (slack reg2reg 0.0, in2reg 1.1, in2out 39.5, reg2out 7.0 ps) |
| Cell area | 180,630 | 180,303 (-0.2%) |
| `u_vpu` | 46,587 | 46,679 (+0.2%) |
| `u_vecmul_cast` | 6,599 | 6,582 |
| Power (vectorless) | 34.4 mW | 34.06 mW |
| Leaf instances | 42,611 | 42,448 |
| Gated flops | 3,272 of 3,843 | 3,272 of 3,843 |

The change moves a constant in the output shifter, so there is no real area or timing effect; the differences are the optimizer's run-to-run variation. The operator comparison matrix was rerun on the same RTL (`standalone-comparison-results.md`): all modules meet 3.3 ns, `tr_rmsnorm` 17,100, `ibert_rmsnorm` 11,308, the VPU alone 48,053 (gated, 10% boundary delay), energies per tile within 3% of the previous round. The FPGA fits below are on `eed162c` (Q5.7) and were not rerun.

## FPGA fit (Cyclone IV E)

Quartus Prime 21.1.0 Lite, EP4CE115F23I7, fits of Nov 20 2026 on `tr-vpu_rtl` at `eed162c` (the ASIC runs above are on earlier RTL). Flow: `docs/platform/fpga_synthesis.md`;
projects `fpga/gen` (`fpgnix`: XBOX accelerator with the frozen RISC-V core) and `fpga/tr_nonlinear_vpu_standalone` (VPU alone, virtual pins).

| | `fpgnix` (SoC) | `tr_nonlinear_vpu` (standalone) |
|---|---|---|
| Logic elements | 67,185 / 114,480 (59%) | 4,997 (4%) |
| Combinational functions | 56,183 | 4,942 |
| Registers | 24,533 | 1,282 |
| 9-bit multipliers | 161 / 532 (30%) | 73 / 532 (14%) |
| Memory bits | 3,062,048 / 3,981,312 (77%) | 0 |
| Restricted Fmax, Slow 1200mV 100C | 15 MHz | 62.5 MHz |
| Clock in use | `clk10` = 25 MHz x 2/5 = 10 MHz (PLL) | see the note on the power clock |
| Total thermal power | 508.25 mW | 171.12 mW |
| Core dynamic | 251.89 mW | 41.49 mW |
| Core static | 112.22 mW | 99.10 mW |
| I/O | 144.14 mW | 30.53 mW |

- Power: PowerPlay vectorless estimate, confidence Low ("insufficient toggle rate data"): the dynamic figures assume default toggle rates (12.5%) and are an upper-bound guess, not an activity measurement.
  Core static is device leakage (99 to 112 mW), not a property of the design. The I/O power of the standalone VPU comes from its 614 virtual pins and is not meaningful; the design-attributable number is the core dynamic power.
- The SoC closes timing on its 10 MHz system clock with 15 MHz Fmax. The path that limits the SoC at 15 MHz was not examined; the VPU alone reaches 62.5 MHz.
- Power clock of the standalone VPU: the power summary does not record it. The project's SDC constraint is the one that sets it (15.625 ns, 64 MHz, in the committed SDC; 16.0 ns, the Fmax, was recommended). The dynamic number scales linearly with it.
- Against the paper-era standalone fit of the VPU (`main`, `fpga/tr_nonlinear_vpu_standalone/RESULTS.md`: 3,434 LEs, 1,020 registers, 56 multipliers, 65.84 MHz, 40.2 mW dynamic + 99.0 mW static): the Llama VPU is 46% larger in LEs (4,997),
  has 26% more registers (1,282) and 30% more multipliers (73), and its Fmax is 5% lower (62.5 MHz). The ASIC runs attribute the growth to the wider vec-mul, the shared max and the 12-bit output path; the FPGA breakdown was not examined. The dynamic power estimate is 3% higher.
  The two fits differ in RTL and in the operators implemented (the paper-era design had GELU), so this is a size comparison of the whole unit, not of one operator.
- The first Quartus run needed one RTL change: `tr_ln_alu.sv` had `$error` checks in a generate block that Quartus 21.1 Lite rejects (error 10170); they are now hidden from synthesis tools with `translate_off` (`eed162c`).
- Throughput (cycles divided by Fmax) was not recomputed for the new VPU: the paper-era cycles (Table II) do not apply, and the pilot cycle counts (15 / 21 / 25) are the controller's pass sequences, not command latencies.

## History

| Run | RTL | Result | Fix applied afterwards |
|---|---|---|---|
| top level | `7d7431e` | -622 ps, area 216,490 (VPU 106,590) | register stage after the ln, so `pre_ln`, ln, round-back and `post_ln` are no longer one stage (`2c7ce3a`) |
| backbone alone | `2c7ce3a` | met, area 26,760 (all 8 ln lanes) | none |
| VPU alone | `23df382` | in2reg -134 ps, area 64,893 | `sw_shift` registered in the controller; SwiGLU apply rounding written shifter-first (`e65eb37`) |
| VPU alone | `e65eb37` | in2reg -10 ps, area 56,721 | RMSNorm mean shifter written shifter-first (`c43234e`) |
| top level | `56c819e` | met, area 178,000 | none |
| top level | `d92ec11` | met, area 179,465 (`u_vpu` 46,126, `u_ctrl` 4,335) | VPU register load enables for clock gating (`64f8593`) |
| top level | `27b71b5` | met, area 180,630 (`u_vpu` 46,587, `u_ctrl` 4,349), 85% of flops gated | none |

Other changes made on the way, all bit-exact: GELU-only logic removed (later deleted from the source), `vecmul_out_cast` split into
its own module, ln input width 18 to 13 bits, vec-mul and cast width 32 to 20 bits, SwiGLU gain capped at 10.

## Reading these numbers

- Genus stops at zero slack, so "met" does not show margin. A clock sweep (`run_sweep.tcl`) gives the limit; not run yet.
- Standalone runs of the VPU and the backbone constrain inputs with 30% of the clock as delay. A path that starts at a
  port which is a register output in the full design can fail standalone and meet in the full design (the `sw_shift` and
  `rms_log2n` paths did). Block areas in a standalone run are inflated for the same reason (the cast: 11,557 standalone,
  6,872 between registers, 7,015 in the full design).
- Power is a toggle-rate estimate. Energy per operator needs the VCD flow with the pilot testbenches (`*_energy_tb`).

## Open items

| Item | Estimated effect |
|---|---|
| clock sweep on `tr_soc_top_int` | real timing margin (the vec-mul is now the critical path); area against period |
| unified shift-round-saturate path in `vecmul_out_cast` (softmax, RMSNorm and SwiGLU modes share one shifter) | measured: the 12-bit cast is already 6,626 (-389); a shared shifter is untested |
| energy per operator from the pilots | needs VCD runs |
