# Llama on the VPU: synthesis results

Scope: timing, area and power of the Llama RTL in 65 nm. Audience: RTL and physical-design engineers.
Status: current for RTL `353d5e4` (frozen design, Q6.6 RMSNorm output code). `tr_soc_top_int` meets 3.3 ns. Flow, scripts and raw reports are in the TR-PTQ repository, branch
`tr-vpu_synthesis` (`README.md` there explains how to run; `scripts/run_soc_top.sh` for the top level, `scripts/run_comparison.sh` for the operator modules).
Conditions: Cadence Genus 25.12, `ss_typical_max_0p90v_125c`, clock 3.3 ns, default flow (clock gating inferred from register enables, 30% boundary delay). Areas are Genus
cell area in library units.

## Result

Top level `tr_soc_top_int`, RTL `353d5e4` (run of Nov 21 2026):

| | |
|---|---|
| Timing | met in all groups, 0 violating paths; slack reg2reg 0.0, in2reg 1.1, in2out 39.5, reg2out 7.0 ps |
| Critical path | reg2reg `u_vpu/u_vecmul/out_vec_reg` to `u_vpu/u_max` stage register |
| Cell area | 180,303 |
| Power (vectorless, default activity) | 34.06 mW |
| Sequential instances | 3,890 (3,843 flops, 47 clock-gate latches) |
| Leaf instances | 42,448 |
| Gated flops | 3,272 of 3,843 (85%), 47 clock-gating cells |

Area by block:

| Block | Area |
|---|---|
| `u_req` requantizer | 88,695 |
| `u_vpu` | 46,679 |
| `u_dot` dot-product engine | 37,805 |
| `u_ctrl` | 4,327 |
| `u_mm` | 1,400 |
| everything except `u_req` | 91,608 |

Inside the VPU:

| Block | Area |
|---|---|
| `vec_mul_array_engine` | 13,425 |
| `mac_array_engine` | 9,943 |
| `vecmul_out_cast` (12-bit output) | 6,582 |
| `tr_backbone_wrapper` (ln unit on lane 0) | 4,563 (1,111) |
| `piped_max` (20-bit, shared) | 2,382 |
| `sigma_rom` (64 entries, symmetric) | 1,585 |
| `scalar_sub` | 1,017 |
| `rsq_unit` (reciprocal-sqrt unit, 2 x 32 x 12 b) | 530 |
| `shared_lut_rom` | 127 |
| glue (muxes, registers, shifters) | about 6,530 |

The Q6.6 output code (`RMS_SHIFT` 6 instead of 5 in `vecmul_out_cast`) moves a constant in the output shifter; against the Q5.7 run of the same flow (`27b71b5`: 180,630, `u_vpu` 46,587, 34.4 mW) the differences
(-0.2% total, +0.2% VPU) are the optimizer's response to a slightly different netlist (Genus is deterministic, but a constant change can move a large block by a few percent either way; the standalone VPU moved by -1.8%), not a cost of the change.

Things learned from the runs (see History for the revisions):
- The sigma table shrank from 256 to 64 entries (symmetric) but its area only from 1,674 to 1,592. A lookup costs its per-lane logic
  (eight lanes, each with the absolute value, the conditional subtract and a 6-input decode), not its table bits: about 200 per lane.
  Table size is not an area lever here; accuracy is unchanged within noise.
- The critical path moved from the ln stage (`56c819e`) to the vec-mul. Genus stops at zero slack, so no run shows margin; the clock sweep is still open.
- The requantizer was 63,739 in a run where the VPU was failing timing and 86,000 to 89,300 in runs that met it, with the same RTL each time:
  once the critical path moves, the optimizer upsizes it. Compare areas only between runs that meet timing, and quote the change on the blocks
  that were modified, not the total.
- Clock gating (VPU register load enables, `27b71b5`): Genus gates 85% of the SoC flops, but the VPU is not smaller in the SoC (+1.0% against `d92ec11`); why was not analyzed (the VPU alone shrinks by 6% with gating).
  The benefit is in switching energy, which the vectorless power figure does not show: the activity-based comparison is in `standalone-comparison.md` (VPU alone: energy per tile 0.29x to 0.44x with gating).
- Against the paper-era design: the ISCAS VPU synthesized standalone at 42,612; the Llama VPU is 46,679 in the SoC (+10%), mostly the wider vec-mul and shared max.
- Software cost of the same dataflow: RMSNorm of one 8-element tile takes 15 cycles (energy pilot) against 23 for the paper's RMSNorm schedule.

## FPGA fit (Cyclone IV E)

Quartus Prime 21.1.0 Lite, EP4CE115F23I7, fits of Nov 21 2026 on `tr-vpu_rtl` at `353d5e4` (frozen design). Flow: `docs/platform/fpga_synthesis.md`;
projects `fpga/gen` (`fpgnix`: XBOX accelerator with the frozen RISC-V core; reports in `fpga/gen/output_files/`) and `fpga/tr_nonlinear_vpu_standalone` (VPU alone, virtual pins, clock constraint 16.0 ns).

| | `fpgnix` (SoC) | `tr_nonlinear_vpu` (standalone) |
|---|---|---|
| Logic elements | 67,106 / 114,480 (59%) | 5,004 (4%) |
| Combinational functions | 56,183 | 4,932 |
| Registers | 24,533 | 1,282 |
| 9-bit multipliers | 161 / 532 (30%) | 73 / 532 (14%) |
| Memory bits | 3,062,048 / 3,981,312 (77%) | 0 |
| Restricted Fmax, Slow 1200mV 100C | 15.4 MHz (system PLL clock) | 62.05 MHz |
| Clock in use | `clk10` = 25 MHz x 2/5 = 10 MHz (PLL); worst setup slack +13.8 ns | 62.5 MHz (power analysis clock, from the SDC) |
| Total thermal power | 517.02 mW | 168.69 mW |
| Core dynamic | 260.70 mW | 39.06 mW (clock domain 32.93 mW) |
| Core static | 112.18 mW | 99.10 mW |
| I/O | 144.14 mW | 30.53 mW |

- Timing: the SoC meets all its clocks (worst setup slack +1.6 ns over all domains, slow 100C corner); its 10 MHz system clock has 15.4 MHz of Fmax. The path that limits the SoC at 15 MHz was not examined.
  The standalone VPU reaches 62.05 MHz and misses its 16.0 ns constraint by 0.12 ns at the slow corner; the Fmax is the reported number, not the constraint.
- Power: PowerPlay vectorless estimate, confidence Low ("insufficient toggle rate data"): the dynamic figures assume default toggle rates (12.5%) and are an upper-bound guess, not an activity measurement.
  Core static is device leakage (99 to 112 mW), not a property of the design. The I/O power of the standalone VPU comes from its 614 virtual pins and is not meaningful; the design-attributable number is the core dynamic power.
- Against the previous fits (Nov 20, `eed162c`, Q5.7 RMSNorm code): `fpgnix` 67,185 LEs, 15 MHz, 251.89 mW core dynamic; standalone 4,997 LEs, 4,942 combinational functions, 62.5 MHz, 41.49 mW core dynamic (power clock not recorded then).
  The Q6.6 change moves the fits by under 0.2% in logic and under 1% in Fmax; the dynamic power estimates move by about 4% in opposite directions, within what a vectorless estimate resolves.
- Against the paper-era standalone fit of the VPU (`main`, `fpga/tr_nonlinear_vpu_standalone/RESULTS.md`: 3,434 LEs, 1,020 registers, 56 multipliers, 65.84 MHz, 40.2 mW dynamic + 99.0 mW static): the Llama VPU is 46% larger in LEs (5,004),
  has 26% more registers (1,282) and 30% more multipliers (73), and its Fmax is 6% lower (62.05 MHz). The ASIC runs attribute the growth to the wider vec-mul, the shared max and the 12-bit output path; the FPGA breakdown was not examined. The dynamic power estimate is 3% lower.
  The two fits differ in RTL and in the operators implemented (the paper-era design had GELU), so this is a size comparison of the whole unit, not of one operator.
- Quartus needed two fixes on the way: `tr_ln_alu.sv` had `$error` checks in a generate block that Quartus 21.1 Lite rejects (error 10170), now hidden from synthesis tools with `translate_off` (`eed162c`); the standalone `.qsf` listed the removed `recip_rom.sv` instead of `rsq_unit.sv`.
- Throughput (cycles divided by Fmax) was not recomputed for the new VPU: the paper-era cycles (Table II) do not apply, and the pilot cycle counts (15 / 21 / 25) are the controller's pass sequences, not command latencies.

## History

| Run | RTL | Result | Fix applied afterwards |
|---|---|---|---|
| top level | `7d7431e` | -622 ps, area 216,490 (VPU 106,590) | register stage after the ln, so `pre_ln`, ln, round-back and `post_ln` are no longer one stage (`2c7ce3a`) |
| backbone alone | `2c7ce3a` | met, area 26,760 (all 8 ln lanes) | none |
| VPU alone | `23df382` | in2reg -134 ps, area 64,893 | `sw_shift` registered in the controller; SwiGLU apply rounding written shifter-first (`e65eb37`) |
| VPU alone | `e65eb37` | in2reg -10 ps, area 56,721 | RMSNorm mean shifter written shifter-first (`c43234e`) |
| top level | `56c819e` | met, area 178,000 (`u_vpu` 46,706), 33.3 mW | reciprocal-sqrt unit, 64-entry sigma, 12-bit codes (`d92ec11`, accuracy) |
| top level | `d92ec11` | met, area 179,465 (`u_vpu` 46,126, `u_ctrl` 4,335), 34.0 mW | VPU register load enables for clock gating (`64f8593`) |
| top level | `27b71b5` | met, area 180,630 (`u_vpu` 46,587, `u_ctrl` 4,349), 85% of flops gated, 34.4 mW | RMSNorm output code Q6.6 (`353d5e4`, accuracy) |
| top level | `353d5e4` | met, area 180,303 (`u_vpu` 46,679, `u_ctrl` 4,327), 34.06 mW | none |

Other changes made on the way, all bit-exact: GELU-only logic removed (later deleted from the source), `vecmul_out_cast` split into
its own module, ln input width 18 to 13 bits, vec-mul and cast width 32 to 20 bits, SwiGLU gain capped at 10.

## Reading these numbers

- Genus stops at zero slack, so "met" does not show margin. A clock sweep (`run_sweep.tcl`) gives the limit; not run yet.
- Standalone runs of the VPU and the backbone constrain inputs with 30% of the clock as delay. A path that starts at a
  port which is a register output in the full design can fail standalone and meet in the full design (the `sw_shift` and
  `rms_log2n` paths did). Block areas in a standalone run are inflated for the same reason (the cast: 11,557 standalone,
  6,872 between registers, 7,015 in the full design).
- Power here is a toggle-rate estimate. Energy per operator comes from the VCD flow with the pilot testbenches (`*_energy_tb`), in `standalone-comparison.md`.

## Open items

| Item | Estimated effect |
|---|---|
| clock sweep on `tr_soc_top_int` | real timing margin (the vec-mul is now the critical path); area against period |
| unified shift-round-saturate path in `vecmul_out_cast` (softmax, RMSNorm and SwiGLU modes share one shifter) | the 12-bit cast is 6,582; a shared shifter is untested |
