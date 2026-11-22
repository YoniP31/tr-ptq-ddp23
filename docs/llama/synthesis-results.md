# Llama on the VPU: synthesis results

Scope: timing, area and power of the Llama RTL in 65 nm. Audience: RTL and physical-design engineers.
Status: current for RTL `353d5e4` (frozen design, Q6.6 RMSNorm output code). `tr_soc_top_int` meets 3.3 ns. Flow, scripts and raw reports are in the TR-PTQ repository, branch
`tr-vpu_synthesis` (`README.md` there explains how to run; `scripts/run_soc_top.sh` for the top level, `scripts/run_comparison.sh` for the operator modules).
Conditions: Cadence Genus 25.12, `ss_typical_max_0p90v_125c`, clock 3.3 ns, default flow (clock gating inferred from register enables, 30% boundary delay). Areas are Genus
cell area in µm².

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

The Q6.6 output code (`RMS_SHIFT` 6 in `vecmul_out_cast`) moves a constant in the output shifter; it does not change the area or timing beyond the optimizer's response to a slightly different netlist (a constant change can move a large block by a few percent either way).

Notes:
- A lookup costs its per-lane logic (eight lanes, each with the absolute value, the conditional subtract and a 6-input decode), not its table bits: about 200 per lane for the sigma table. Table size is not an area lever here; accuracy is unchanged within noise (64 against 256 entries).
- The critical path is the vec-mul output register to the shared max stage. Genus stops at zero slack, so no run shows margin; the clock sweep was not run.
- The requantizer area depends on whether the VPU meets timing in the same run (63,739 in a run where the VPU failed timing, 86,000 to 89,300 in runs that met it, same RTL): compare areas only between runs that meet timing, and quote the change on the blocks that were modified.
- Clock gating (VPU register load enables): Genus gates 85% of the SoC flops; the benefit is in switching energy, which the vectorless power figure does not show. The activity-based comparison is in `standalone-comparison.md` (VPU alone: energy per tile 0.29x to 0.44x with gating).
- Against the paper-era design: the ISCAS VPU synthesized standalone at 42,612; the Llama VPU is 46,679 in the SoC (+10%), mostly the wider vec-mul and shared max.
- RMSNorm of one 8-element tile takes 15 cycles (energy pilot) against 23 for the paper's single-tile RMSNorm schedule.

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
- Against the paper-era standalone fit of the VPU (`main`, `fpga/tr_nonlinear_vpu_standalone/RESULTS.md`: 3,434 LEs, 1,020 registers, 56 multipliers, 65.84 MHz, 40.2 mW dynamic + 99.0 mW static): the Llama VPU is 46% larger in LEs (5,004),
  has 26% more registers (1,282) and 30% more multipliers (73), and its Fmax is 6% lower (62.05 MHz). The ASIC runs attribute the growth to the wider vec-mul, the shared max and the 12-bit output path; the FPGA breakdown was not examined. The dynamic power estimate is 3% lower.
  The two fits differ in RTL and in the operators implemented (the paper-era design had GELU), so this is a size comparison of the whole unit, not of one operator.
- Throughput (cycles divided by Fmax) was not recomputed for the new VPU: the paper-era cycles (Table II) do not apply, and the pilot cycle counts (15 / 21 / 25) are the controller's pass sequences, not command latencies.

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
