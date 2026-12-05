# Llama on the VPU: gate-level power

Scope: power and energy of the shared VPU, the dedicated Taylor-Region operator blocks, the divider-based `ibert_*` blocks and the matmul dot engine from netlist simulation. Audience: thesis results chapter.
Status: measured 2026-12-04/05 (`ibert_*` blocks 2026-12-05) on the netlists of RTL `353d5e4`; nothing in the RTL, the netlists of the frozen synthesis or the frozen results was changed. These
numbers refine the activity-based figures of [standalone-comparison](standalone-comparison.md), which used RTL activity of one repeated tile.

## Why

The RTL activity files annotate every flop but only 18% of the nets of the VPU netlist and none of its 14 clock-gating cells, so the power of the combinational logic
(two thirds of the VPU's) was propagated statistically; and the pilots held one input vector constant. Both are removed here.

## Method

- **Netlists:** the VPU (`tr_nonlinear_vpu`), `tr_rmsnorm`, `tr_swiglu`, `tr_softmax` and `ibert_rmsnorm`, `ibert_swiglu`, `ibert_softmax` from the operator-comparison synthesis (Genus 25.12, clock gating inferred, 10% boundary delay,
  3.3 ns, `ss_typical_max_0p90v_125c`). The dot engine (`dot_product_engine`, M = 4, N = 8 as in `tr_soc_top_int`) was synthesized here with the same flow through a wrapper that only
  sets the parameters: timing met, cell area 46,740, 99% of its flops gated.
- **Simulation:** Xcelium with the ARM 65 nm cell models and SDF path delays (100% annotated; timing checks off). Stimulus changes 0.33 ns after the clock edge (the synthesis input delay),
  outputs are sampled 0.1 ns before the next edge.
- **Stimulus:** 16 consecutive tiles of real Llama-3.2-1B data (golden package `golden_vectors.npz`), the same for all designs: one 128-element RMSNorm row (16 sum-of-squares passes, one scale, 16 apply passes), 16 SwiGLU groups
  (both passes and the row gain), 16 softmax tiles. The VPU testbenches replicate the controller's pass sequence of `tr_soc_ctrl_int` (the controller itself, SRAM and bus are not simulated).
- **Checks:** each netlist simulation gives the same outputs as the RTL simulation of the same testbench; the VPU's outputs are identical to the dedicated `tr_*` modules' outputs for all three
  operators (the `ibert_*` modules compute a different approximation, bit-exact to their own golden model in the RTL regressions); the dot engine's accumulators equal the exact integer reference.
- **Power:** Genus `report_power` on the netlist with the netlist VCD (all nets, flops and clock-gating cells annotated). Energy per tile = average power x VCD window / 16
  (the window includes the idle cycles of the testbench's handshake).

## Results: operators (16-tile pilots)

| Pilot | Power (uW) | of which register / logic / clock | Cycles per tile | Energy per tile (pJ) | Same stimulus, RTL activity (uW / pJ) |
|---|---|---|---|---|---|
| `tr_rmsnorm` | 381 | 180 / 175 / 26 | 11.5 | 14.5 | 401 / 15.2 |
| VPU, RMSNorm | 1,061 | 337 / 682 / 41 | 11.4 | 40.0 | 1,458 / 55.0 |
| `tr_swiglu` | 998 | 275 / 696 / 27 | 21.4 | 70.4 | 1,346 / 94.9 |
| VPU, SwiGLU | 1,239 | 407 / 787 / 45 | 25.1 | 102.8 | 1,609 / 133.4 |
| `tr_softmax` | 541 | 173 / 346 / 23 | 11.1 | 19.9 | 674 / 24.7 |
| VPU, softmax | 656 | 263 / 355 / 39 | 31.1 | 67.4 | 730 / 75.0 |
| `ibert_rmsnorm` | 279 | 186 / 49 / 44 | 248.9 | 229.1 | 281 / 231.0 |
| `ibert_swiglu` | 354 | 172 / 143 / 39 | 401.4 | 469.1 | 418 / 553.0 |
| `ibert_softmax` | 261 | 151 / 74 / 36 | 207.1 | 178.2 | 279 / 190.4 |

| VPU / dedicated | Power | Energy per tile | Energy ratio published so far (single tile, RTL activity) |
|---|---|---|---|
| RMSNorm | 2.8x | 2.8x | 2.7x |
| SwiGLU | 1.2x | 1.5x | 1.8x |
| Softmax | 1.2x | 3.4x | 3.7x |

| Divider-based against dedicated Taylor-Region (`ibert_*` / `tr_*`) | Power | Energy per tile | Published so far |
|---|---|---|---|
| RMSNorm | 0.73x | 15.8x | 17.0x |
| SwiGLU | 0.35x | 6.7x | 7.9x |
| Softmax | 0.48x | 9.0x | 10.4x |

| Shared VPU against divider-based (VPU / `ibert_*`) | Power | Energy per tile | Energy, published so far |
|---|---|---|---|
| RMSNorm | 3.8x | 0.17x | 0.16x |
| SwiGLU | 3.5x | 0.22x | 0.22x |
| Softmax | 2.5x | 0.38x | 0.36x |

The `ibert_*` blocks draw less power (their lanes run one after another through one divider) but take 19 to 22 times the cycles of the `tr_*` blocks, so their energy per tile is 7 to 16 times
higher; the VPU uses 2.6 to 5.8 times less energy than they do. With the per-token tile counts of the section on the accelerator level (context 256, one layer) the three `ibert_*` blocks would use
about 780 nJ against 195 nJ for the VPU and 100 nJ for the `tr_*` blocks.

Reading:
- The VPU's cost is confirmed, and for SwiGLU and softmax it is mostly time, not power: about 1.2 times the dedicated block's power. Softmax takes 31 cycles per tile as a sequence of
  separate passes against 11 for the dedicated block's single command. The cycle counts are those of the testbench's handshake, not of the SoC controller, and the energy ratios scale with them.
- The RTL-activity method overstates power by 5 to 37% on the same stimulus for the VPU and `tr_*` pilots (1 to 18% for the `ibert_*` ones, 29 to 55% for the dot engine below), mostly in the logic; it should not be used for absolute numbers.

## Where the VPU's power goes (netlist, uW)

| Block | RMSNorm | SwiGLU | Softmax |
|---|---|---|---|
| `u_vecmul` | 323 | 605 | 99 |
| `u_mac` | 294 | 27 | 105 |
| `u_vecmul_cast` | 94 | 167 | 32 |
| `u_sigma` | 66 | 63 | 12 |
| `u_max` | 53 | 74 | 25 |
| `u_backbone` | 29 | 19 | 173 |
| `u_sub` | 20 | 17 | 29 |
| `u_rsq`, `u_rom` | 2 | 1 | 19 |
| top level (crossbar multiplexers, output register) | 180 | 267 | 161 |
| total | 1,061 | 1,239 | 656 |

Dedicated modules for comparison: `tr_rmsnorm` 381 (its sum-of-squares block `u_ss` 135, the rest, with the apply multipliers, 246); `tr_swiglu` 998 (`swiglu_core` 786); `tr_softmax` 541.

RMSNorm gap (1,061 - 381 = 680 uW), approximately: top-level multiplexers and output register 180 (27%); vec-mul and cast against the dedicated apply logic about 170 (25%); MAC against `u_ss`
294 - 135 = 159 (23%); blocks RMSNorm does not use (`u_sigma`, `u_max`, `u_sub`) 139 (20%); backbone and `rsq_unit` about 30 (4%). The unused blocks toggle because their combinational inputs
follow the data; with the constant data of the single-tile pilots they showed almost no switching.

Holding the inputs of unused blocks still (operand isolation) could save at most about 13% on RMSNorm (2.8x to about 2.4x), 5% on SwiGLU and 4% on softmax. These are upper bounds from the
block powers; nothing was implemented.

## Results: matmul dot engine

Two row-tiles of a streaming matmul over 256 contraction tiles (512 beats of 4 x 8 weights): layer-8 `gate_proj` rows and the layer's pre-MLP norm output. A beat is one 4x8 weight tile
(32 multiply-accumulates). Fed back to back, and with one beat every 4 cycles (the rate of the SoC sequencer, [cycle counts](cycle-counts.md)).

| Feed rate | Power (uW) | Energy per beat (pJ) | per 8-wide MAC operation | per MAC | RTL activity, same stimulus (uW) |
|---|---|---|---|---|---|
| 1 beat per cycle | 12,880 | 43.2 | 10.8 | 1.35 | 16,616 |
| 1 beat per 4 cycles | 3,451 | 45.6 | 11.4 | 1.42 | 5,347 |

The energy per operation hardly depends on the rate (the registers are gated between beats). The standalone netlist is larger than `u_dot` inside the SoC (46,740 against 37,805 cell area), so
the in-SoC energy may be lower.

## At accelerator level: extra energy of sharing against the matmul

Extra energy of the VPU over the dedicated blocks per tile (netlist): RMSNorm 25.5 pJ, SwiGLU 32.4 pJ, softmax 47.5 pJ. Llama-3.2-1B, one generated token: per layer 512 RMSNorm tiles
(two rows of 2048), 1,024 SwiGLU groups (8192), and 32 heads x context/8 softmax tiles; 16 layers plus the final norm. Matmul: 38.6 million beats per token (1,900,544 weight tiles per layer,
16 layers, plus the output head over 128,256 vocabulary rows), at 45.6 pJ per beat.

| Context | Extra energy of sharing per token | Matmul dot-engine energy per token | Ratio |
|---|---|---|---|
| 256 | 1.52 uJ | 1.76 mJ | **0.09%** |
| 1024 | 3.86 uJ | 1.76 mJ | **0.22%** |

(Layers without the output head: 0.11% and 0.28%; with the back-to-back energy per beat: 0.09% and 0.23%.) The attention score matmul (q . K), about 3% of a layer's matmul work at context 1024,
is not counted, and neither are the requantizer, controller, SRAM, DRAM or CPU; counting them would lower the ratio.

## Area, for the same comparison

VPU 48,053 against 62,044 for the sum of the three dedicated `tr_*` blocks (-22.6%; -15.6% with the controller) and 58,300 for the three `ibert_*` blocks (-17.6%; -10.2%), in library units; the library's `NAND2_X1M` is 1.44 units, so the VPU is about 33 kGE,
the three blocks 43 kGE and `tr_soc_top_int` (180,303) 125 kGE.

## Found on the way

`tb_soc/tr_nonlinear_vpu/tr_nonlinear_vpu_swiglu_energy_tb.sv` (the pilot behind the published VPU SwiGLU energy) computes the row gain with the limit of the former 8-bit output code
(127 << 10); the controller uses 2047 << 10. Its outputs differ from the dedicated block's; the published VPU SwiGLU figure was measured with that gain. The testbenches used here follow the
controller. The frozen testbench was not changed.

## Limitations

- No clock tree, no wire parasitics (wireload), SDF without interconnect delays; power at the slow, hot corner used for synthesis.
- One data set per operator (16 tiles), one for the dot engine; no activity of the SoC controller, SRAM or bus.
- Per-token energies are unit-level energies times tile counts, not a simulation of a token.

## Reproducing

Scripts: `tools/scripts/gls_power/` (copies; they run from `TR-PTQ_runs/`, see its README). Order: `gen.py`, `gen_ibert.py`, `sim.sh`, `run_gls.sh` (the `ibert_*` ones with `NAMES="ibert_rmsnorm ibert_swiglu ibert_softmax"`), `summarize_mt.py`; for the dot engine `synth.sh`,
`gen_dot_data.py`, `gen_dot.py`, `sim_dot.sh`, `power.sh`. Power reports: `TR-PTQ_runs/hier/reports/` (not under version control).
