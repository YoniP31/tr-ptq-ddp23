# Llama on the VPU: hardware specification

Scope: what the RTL does for Llama, as built. Audience: RTL and firmware engineers.
Status: verified against C++ golden models that equal the Python reference
(`tools/models/vpu_ops.py`); RTL commit `56c819e` (branch `tr-vpu_rtl`).
Port-level detail of every module: `src/ips/tr_ptq/docs/module_reference/`.

## Operators and host sequences

The VPU is 8 lanes wide. RMSNorm and SwiGLU rows are longer, so the host sequences them in tiles (8 elements). Every
command stages its 8-element input the same way: lanes 0 to 3 through the requantizer pass-through (`c_vec`), lanes 4
to 7 through `ext_sram_b`. A result is read from MEM1 line 4 (bytes 0 to 7 in words 0 and 1).

| Operator | Sequence for one row |
|---|---|
| RMSNorm (n elements) | write `RMS_LOG2N`; per tile: stage x, command `0x07` (first tile) or `0x08`; then `0x09` once; per tile: stage x, `0x0A`, read 8 outputs |
| SwiGLU (n elements) | pass 1, per group: stage gate, `0x05`; stage up, `0x06`. Then `0x0B` and read the gain `e`. Pass 2, per group: stage gate, `0x05`; stage up, `0x0C`, read 8 outputs |
| Softmax tile | stage x, `0x01`, read 8 probabilities and `z` |

Commands and registers:

| Command | Operation |
|---|---|
| `0x01` | softmax tile: Q0.8 probabilities and `z = sat8(max + ln S)` |
| `0x05` | SwiGLU silu group: `silu_s = sat12(round(x * sigma[x] / 4))` into the 12-bit `scratch_a` |
| `0x06` | SwiGLU max group: running maximum of `abs(silu_s * up)` over the row |
| `0x07`, `0x08` | RMSNorm sum of squares (accumulator cleared on `0x07`) |
| `0x09` | RMSNorm scale: mean, ln, rounded -0.5x, sign-guarded exp, `inv_rms` register |
| `0x0A` | RMSNorm apply: `sat8(round(x * inv_rms / 256))` |
| `0x0B` | SwiGLU row gain `e` from the running maximum (consumes and clears it) |
| `0x0C` | SwiGLU apply: `sat8(round_shift(4 * silu_s * up, 10 - e))` |

| Address | Register | Notes |
|---|---|---|
| `0x18` | `RMS_LOG2N` | log2 of the RMSNorm row length; `host_regs[6]` in the xbox wrapper |
| `0x1C` | `SW_E` | read-only SwiGLU row gain (signed); the xbox also writes it to MEM1 line 4, word 2 after `0x0B` |
| `0x20` | `SM_Z` | read-only softmax tile `z`; the xbox writes it to MEM1 line 4, word 2 after `0x01` |

Probabilities are held on the output only while the command is in its done state; capture them before issuing a read.

## What was built, by block

| Block | Change | Operators |
|---|---|---|
| `tr_ln_alu` | piecewise-linear mantissa fit, 2 segments, 8-bit constants: `yq = (aq*L*2^B + A[seg]*fk + B[seg]*2^B + 2^(c-1)) >>> c` | all |
| `tr_backbone_wrapper` | one ln unit for all operators at B = 6 (inputs with 4 fractional bits are shifted up by 2, the Q.6 result is rounded back and saturated); input clamped to 13 bits (largest reachable value 4096); extra register stage after the ln | all |
| `post_ln_modifier` | mode 11: rounded `-0.5x` | RMSNorm |
| `mac_array_engine` (in the VPU) | accumulates the sum of squares across tiles | RMSNorm, softmax |
| RMSNorm scale path | `mk = round(S >> (4 + log2N - 2))`, saturated to 16 bits; `inv_rms` 12 bits unsigned with 8 fractional bits; growth branch through `recip_rom` | RMSNorm |
| `vec_mul_array_engine` | second operand 12 bits; results 20 bits | RMSNorm, SwiGLU |
| `vecmul_out_cast` | scale modes `011` softmax probabilities (unsigned saturate), `101` RMSNorm apply, `110` SwiGLU apply (shifter first, then +1 and shift: round half up) | all |
| `sigma_rom` | 256 x 6 bits, sigmoid in Q.6 for every int8 gate code (equals the exp-ln-exp chain at 6 fractional bits) | SwiGLU |
| `scratch_a` | 12 bits per lane | SwiGLU |
| `piped_max` | 20 bits, input selectable: softmax row max or `abs(silu*up)` | SwiGLU, softmax |
| Controller | commands above, registers, gain function `e = max k in [-8,10] with 4*max*2^k <= 127*2^10`, `sw_shift = 10 - e` registered | all |

Row gain: real `ffn_h = y_i8 * up_scale / 2^e`. The cap `e <= 10` keeps the shift non-negative; real rows have
`e` between -3 and 2.

## Build flavors

`GELU_EN` (macro `GELU_ENABLE`, default off) selects GELU support. The default build omits everything only GELU needs:
the ln unit on lanes 1 to 7, `pre_ln_modifier`, `alpha_stabilizer`, `symmetry_modifier`, `scratch_b`, two vec-mul cast
modes. Lane 0 keeps the ln because softmax and RMSNorm read it. Details: `src/ips/tr_ptq/docs/architecture.md`.

## Verification

Regression: `cd src/ips/tr_ptq/workspace; python3 ../verification/verify_block.py <block>`.
All rows below are bit-exact in the default build; the GELU build also passes `gelu` and `gelu_fused`.

| Piece | Test | Size |
|---|---|---|
| ln unit | `ln`, ten `(width, bits, segments, constant bits, output)` configurations, exhaustive | up to 2^20 inputs |
| RMSNorm | `rmsnorm`: rows of 8 to 2048, growth branch and saturation included | 160 rows, 65,696 elements |
| SwiGLU | `swiglu`: rows of 8 to 8192, saturating rows, all-zero up row (`e` at the cap) | 40 rows, 76,200 elements |
| Softmax tile | `softmax`: random, masked, equal and clamping tiles; probabilities and `z` | 384 tiles |
| Host protocol | the same flows through `xbox_xlr_trsoc` with the real register and memory protocol | 160 + 32 + 384 rows |
| Real data | the C++ tile functions equal the Python reference on the real Llama rows of the golden files | 1,500 attention tiles, 9 FFN rows, 18 norm rows |

Energy pilot testbenches for all four operators in `tb_soc/tr_nonlinear_vpu/`.

## Deviations from the Python reference

| Deviation | Reason |
|---|---|
| `inv_rms` capped at 4095 (`rms_inv_cap`) | 12-bit register; unreachable for per-token-quantized rows (largest `abs(x)` is 127) |
| sigmoid from a ROM instead of the exp-ln-exp chain | identical values, no passes on the shared backbone |
| SwiGLU gain capped at 10 (`sw_gain_max`) | removes the left-shift case; no real row exceeds 2; end-to-end unchanged |
| `ln` input clamp at 8191 | unreachable with the shipped controller |

## Limitations

- **ViT firmware.** The single-tile RMSNorm command `0x03` no longer exists and GELU is off by default. The library
  `src/ips/pulpenix_sw/apps/libs/tr_tensor_lib` still issues `0x03` and GELU. Options: port the firmware to the
  tiled sequence (`RMS_LOG2N = 3`, commands `0x07`, `0x09`, `0x0A`) and build with `GELU_ENABLE`, or add a
  compatibility command. The `ISCAS-20261013` branch keeps the old behaviour.
- **MX variants** (`tr_soc_top_mx`, `tr_soc_ctrl_mx`) have not been updated to the new commands, ports and registers.
- **`FALLBACK`** (cheaper configuration) exists only in software. Its one-segment ln returns `ln(1) = 1 LSB`, which breaks
  GELU at saturation. The `ln_zero_one` knob fixes that but costs accuracy on the Llama operators, so it is off.
- **Softmax orchestration** (int32 row maximum, requantization per head, skipping fully masked tiles, log-sum-exp over
  tile `z`, rescale, P times V) runs on the CPU; its integer version is not validated ([roadmap](ROADMAP.md)).
- `softmax_baseline` (a standalone paper-era module) mismatches its model by up to 13; it did before this work.
