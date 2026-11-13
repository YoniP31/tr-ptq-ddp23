# Llama on the VPU: synthesis results

Scope: timing, area and power of the Llama RTL in 65 nm. Audience: RTL and physical-design engineers.
Status: `tr_soc_top_int` meets 3.3 ns, for both the earlier RTL (`56c819e`) and the HW2 RTL (`d92ec11`, reciprocal-sqrt unit,
64-entry sigma, 12-bit RMSNorm / SwiGLU codes). Flow, scripts and raw reports are in the TR-PTQ repository, branch
`tr-vpu_synthesis` (`README.md` there explains how to run).
Conditions: Cadence Genus 25.12, `ss_typical_max_0p90v_125c`, clock 3.3 ns. Areas are Genus
cell area in library units.

## Result

Top level `tr_soc_top_int`, two RTL versions at the same flow and constraint:

| | `56c819e` (before) | `d92ec11` (HW2) |
|---|---|---|
| Timing | met in all groups, 0 violating paths | met in all groups, 0 violating paths |
| Critical path | `s1_vec_in` to `s1b_ln_y` (ln stage) | `u_vpu/u_vecmul/a_reg` to `prod_reg` (vec-mul), slack 0 ps; in2reg 0.2 ps, reg2out 1.2 ps |
| Cell area | 178,000 | 179,465 |
| Power (vectorless, default activity) | 33.3 mW | 34.0 mW |
| Sequential instances | 3,821 | 3,867 |
| Leaf instances | n/a | 43,294 |

Area by block:

| Block | `56c819e` | `d92ec11` | Change |
|---|---|---|---|
| `u_req` requantizer | 86,091 | 89,261 | +3,170 (same RTL; see below) |
| `u_vpu` | 46,706 | 46,126 | -580 (-1.2%) |
| `u_dot` dot-product engine | 36,883 | 36,939 | +56 |
| `u_ctrl` | 4,942 | 4,335 | -607 (-12%) |
| `u_mm` | 1,415 | 1,415 | 0 |
| everything except `u_req` | 89,946 | 88,815 | **-1,131 (-1.3%)** |

Inside the VPU:

| Block | `56c819e` | `d92ec11` |
|---|---|---|
| `vec_mul_array_engine` | 13,338 | 13,233 |
| `mac_array_engine` | 9,920 | 9,906 |
| `vecmul_out_cast` | 7,015 | 6,626 (12-bit output) |
| `tr_backbone_wrapper` (ln unit on lane 0) | 4,461 (1,063) | 4,559 (1,122) |
| `piped_max` (20-bit, shared) | 2,346 | 2,355 |
| `sigma_rom` | 1,674 | 1,592 |
| `scalar_sub` | 1,052 | 1,029 |
| `recip_rom` | 617 | removed |
| `rsq_unit` (reciprocal-sqrt unit) | - | 514 |
| `shared_lut_rom` | 125 | 134 |
| glue (muxes, registers, shifters) | about 6,200 | about 6,180 |

HW2 against the first RTL: RMSNorm no longer goes through the ln arithmetic, the exp and the growth-branch reciprocal (one controller state,
`recip_rom` removed, the post-ln stage is a pass-through); a 2 x 32-entry 12-bit table indexed by the ln lane's leading-one position and
mantissa (`rsq_unit`, 1.1% of the VPU) gives the inverse rms; the RMSNorm and SwiGLU output codes are 12 bits wide and `vpu_data_out`
is widened accordingly. The whole path is +2.08% perplexity against exact (36 windows: baseline 25.526; 300 windows: baseline 22.846),
against +10.2% before (`docs/llama/accuracy-study.md`).

Things to take from the HW2 run:
- The sigma table shrank from 256 to 64 entries (symmetric) but its area only from 1,674 to 1,592. A lookup costs its per-lane logic
  (eight lanes, each with the absolute value, the conditional subtract and a 6-input decode), not its table bits: 199 per lane against 209.
  Table size is not an area lever here; accuracy is unchanged within noise.
- The critical path moved from the ln stage to the vec-mul. Genus stops at zero slack, so neither run shows margin; the clock sweep is still open.
- The requantizer was 63,739 in a run where the VPU was failing timing, 86,091 in the first RTL and 89,261 here with the same RTL each time:
  once the critical path moves, the optimizer upsizes it. Compare areas only between runs that meet timing, and quote the change on the blocks
  that were modified (-1.3% without the requantizer), not the +0.8% of the total.
- Against the paper-era design: the ISCAS VPU synthesized standalone at 42,612; the Llama VPU is 46,126 (+8%), mostly the wider vec-mul and shared max.
- Software cost of the same dataflow: RMSNorm of one 8-element tile takes 15 cycles (energy pilot) against 23 for the paper's RMSNorm schedule.

## History

| Run | RTL | Result | Fix applied afterwards |
|---|---|---|---|
| top level | `7d7431e` | -622 ps, area 216,490 (VPU 106,590) | register stage after the ln, so `pre_ln`, ln, round-back and `post_ln` are no longer one stage (`2c7ce3a`) |
| backbone alone | `2c7ce3a` | met, area 26,760 (all 8 ln lanes) | none |
| VPU alone | `23df382` | in2reg -134 ps, area 64,893 | `sw_shift` registered in the controller; SwiGLU apply rounding written shifter-first (`e65eb37`) |
| VPU alone | `e65eb37` | in2reg -10 ps, area 56,721 | RMSNorm mean shifter written shifter-first (`c43234e`) |
| top level | `56c819e` | met, area 178,000 | none |
| top level | `d92ec11` | met, area 179,465 (`u_vpu` 46,126, `u_ctrl` 4,335) | none |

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
