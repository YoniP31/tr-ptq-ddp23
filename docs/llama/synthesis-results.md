# Llama on the VPU: synthesis results

Scope: timing, area and power of the Llama RTL in 65 nm. Audience: RTL and physical-design engineers.
Status: `tr_soc_top_int` meets 3.3 ns. Flow, scripts and raw reports are in the TR-PTQ repository, branch
`tr-vpu_synthesis` (`README.md` there explains how to run).
Conditions: Cadence Genus 25.12, `ss_typical_max_0p90v_125c`, clock 3.3 ns, default build (no GELU). Areas are Genus
cell area in library units.

## Result

Top level `tr_soc_top_int`, RTL commit `56c819e`:

| | Value |
|---|---|
| Timing | met in all groups, 0 violating paths (critical stage: `s1_vec_in` to `s1b_ln_y`, the ln stage) |
| Cell area | 178,000 |
| Power (vectorless, default activity) | 33.3 mW |
| Sequential instances | 3,821 |

Area by block:

| Block | Area | Share |
|---|---|---|
| `u_req` requantizer | 86,091 | 48% |
| `u_vpu` | 46,706 | 26% |
| `u_dot` dot-product engine | 36,883 | 21% |
| `u_ctrl` | 4,942 | 3% |
| `u_mm` | 1,415 | 1% |

Inside the VPU:

| Block | Area |
|---|---|
| `vec_mul_array_engine` | 13,338 |
| `mac_array_engine` | 9,920 |
| `vecmul_out_cast` | 7,015 |
| `tr_backbone_wrapper` (ln unit on lane 0: 1,063) | 4,461 |
| `piped_max` (20-bit, shared) | 2,346 |
| `sigma_rom` | 1,674 |
| `scalar_sub` | 1,052 |
| `recip_rom` | 617 |
| `shared_lut_rom` | 125 |
| glue (muxes, registers, shifters) | about 6,200 |

Against the paper-era design: the ISCAS VPU synthesized standalone at 42,612, so the VPU grew by about 4,100 (10%),
mostly the wider vec-mul (+1,900), the wider shared max (+1,900) and the two ROMs (+2,300). The controller grew from
2,212 to 4,942.

The requantizer and dot engine (69% of the chip) are not part of this work. The requantizer was 63,739 in a run where the
VPU was failing timing and 86,091 now with the same RTL: once the critical path moved, the optimizer upsized it.
Compare areas only between runs that meet timing.

## History

| Run | RTL | Result | Fix applied afterwards |
|---|---|---|---|
| top level | `7d7431e` | -622 ps, area 216,490 (VPU 106,590) | register stage after the ln, so `pre_ln`, ln, round-back and `post_ln` are no longer one stage (`2c7ce3a`) |
| backbone alone | `2c7ce3a` | met, area 26,760 (all 8 ln lanes) | none |
| VPU alone | `23df382` | in2reg -134 ps, area 64,893 | `sw_shift` registered in the controller; SwiGLU apply rounding written shifter-first (`e65eb37`) |
| VPU alone | `e65eb37` | in2reg -10 ps, area 56,721 | RMSNorm mean shifter written shifter-first (`c43234e`) |
| top level | `56c819e` | met, area 178,000 | none |

Other changes made on the way, all bit-exact: GELU-only logic removed from the default build, `vecmul_out_cast` split into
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
| clock sweep on `tr_soc_top_int` | real timing margin; area against period |
| unified shift-round-saturate path in `vecmul_out_cast` (softmax, RMSNorm and SwiGLU modes share one shifter) | 2 to 3k, about 1.5% of the chip |
| GELU-build synthesis | area and timing for the ViT configuration |
| energy per operator from the pilots | needs VCD runs |
