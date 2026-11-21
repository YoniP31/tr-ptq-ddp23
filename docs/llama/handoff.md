# Llama on the VPU: handoff for the GPU port

Scope: what a second implementation (for example CUDA, for perplexity runs on full models) needs, and what it must
reproduce. Audience: the engineer porting the datapath. Status: historical. The port exists (`tools/models/fw_torch.py`, bit-exact with the host build of the
firmware) and the perplexity work it was written for is in the [accuracy study](accuracy-study.md); this page is kept as the specification of what the port reproduces.

## Specification

Read `tools/models/vpu_ops.py` as pseudocode: plain integer pipelines, one function per operator, every knob visible
where it is used. `RECOMMENDED` was the configuration to port at the time; the frozen design is `HW` (tables `tables_hw.npz`).

| Function | Operator |
|---|---|
| `ln_unit(x, op_bits, K)` | the shared logarithm unit |
| `rmsnorm(x, gamma, K)`, `rms_trace(x_code, K)` | RMSNorm (`rms_trace` returns the scalar chain: sum, mean, ln, `inv_rms`) |
| `swiglu(gate, up, K)`, `swiglu_silu(gate, K)` | SwiGLU (returns int8 outputs and the row gain) |
| `vpu_softmax_attn.softmax_hw_ex_vec`, `attention_vpu` | the N=8 softmax tile and the CPU-orchestrated attention |

Tables the port needs (all in the golden files): `exp_raw[256]` (exp product for d = -128..127), `sigma[256]`
(SwiGLU sigmoid per int8 gate code), `recip[241]` (RMSNorm growth reciprocal), `ln16[65536]` (softmax ln table).

## Golden vectors

`tools/data/llama32_1b/golden/recommended.npz`; the knob set is stored as JSON in each file.

| Content | Arrays |
|---|---|
| ln unit | inputs and outputs per operand width |
| RMSNorm, real rows | `rms_x`, `rms_gamma`, `rms_y`, and the scalar chain `rms_S`, `rms_mk`, `rms_logs`, `rms_half`, `rms_growth`, `rms_ew`, `rms_inv` with int8 codes and apply outputs |
| RMSNorm, synthetic rows | `rmssyn_*`: lengths 8 to 2048, growth branch, saturation |
| SwiGLU, real rows | `sw_gate_L*`, `sw_up_L*`, `sw_y_L*`, `sw_e_L*`, plus `sw_silu_L*` and `sw_maxp_L*` |
| SwiGLU, synthetic rows | `swsyn_*`: all-zero up row (gain at its cap), tiny products, saturation |
| softmax tile | `sm_tiles`, `sm_probs`, `sm_z` |
| attention | `att_*` for two layers |

Regenerate with `export_golden.py`; its self-check re-derives every output from the stored inputs (0 mismatches).
The C++ functions `rms_*` and `sw_*` of the RTL golden model equal the exported tile arrays on every row.

## What to reproduce, what stays float

Bit-exact: the ln unit, RMSNorm scalar chain and apply, SwiGLU silu, gain and apply, the softmax tile.
Float on purpose (the same split as the hardware plus CPU system): the RMSNorm gamma multiply, the int8 linear layers
(the production checkpoint), and the cross-tile softmax steps (int32 row maximum, requantization per head, log-sum-exp
over tile `z`, rescale, P times V).

## Port target: the firmware dataflow

Port what the platform computes, not the study pipeline of the accuracy study. It is specified by `tools/models/layer_fw.py` (one layer, one token) and
`tools/models/fw_model.py` (the whole model, reading the DDR image written by `tools/scripts/llama32_1b/export_fw_model.py`); the C firmware
(`tr_llama.c`) and the host build reproduce it bit for bit. Differences from the study pipeline: static per-head attention scales, a precomputed BOS,
an int8 tied LM head, and integer cross-tile attention steps.

Per token at position `p >= 1` (float32 residual `x`), for each of the 16 layers:

| Step | Definition |
|---|---|
| RMSNorm 1 | `xc, s = quant_dyn(x)`; VPU RMSNorm on the int8 row (`vpu_ops.rms_trace`, rounded apply) gives `y`; `xn = (y * 1/16) * ln1` |
| q, k, v | `xs, x8 = quant_dyn(xn)`; `acc = W8 . x8` (exact int32); `out = (acc * xs) * w_scale[row]` |
| RoPE | `x * cos + rot(x) * sin`, rot = `[-x2, x1]` on the two halves; tables from `compute_llama3_inv_freq`, stored float32 |
| Attention | q, k, v quantized per head with the static scales of `fw_scales.npz` (`round(x / scale)`); scores `acc = q8 . K8` (int32); codes `clip(((acc - rowmax) * mult + 2^19) >> 20, -128, 127)` with `mult = round(q_scale * k_scale / sqrt(64) * 16 * 2^20)`; 8-key tiles through the VPU softmax (`softmax_hw_ex_vec` with the shipped `ln16` table); integer log-sum-exp over the tile `z` values and rescale (`tools/models/attn_int.py`); `o = y * (v_scale / 255)` |
| Output projection | `o_proj` linear as above, then `x1 = x + o` |
| RMSNorm 2, gate, up | as RMSNorm 1 with `ln2`; gate and up linears |
| SwiGLU | `g8 = round(gate * 16)` (clipped to int8), `u8, us = quant_dyn(up)`; VPU SwiGLU (`vpu_ops.swiglu`, dynamic row gain, `e` capped at 10); `ffn_h = (y8 * us) * 2^-e` |
| Down projection | `down_proj` linear, `x = x1 + out` |

Position 0 is always BOS: its K/V per layer come from `fw_scales.npz` (`bos_k`, `bos_v`, computed once with exact RMSNorm because the VPU RMSNorm
does not handle its massive-activation residual) and are never recomputed. After the last layer: VPU RMSNorm with the final gamma, then the LM head,
which is the tied embedding quantized per row (symmetric int8, scale `max|row| / 127`), with the same dynamic activation quantization and dequantization.

Arithmetic rules that make the result bit-exact: every float operation is an IEEE float32 `+ - * /` or a conversion, in the order written above (no fused
multiply-add, no TF32, no compiler fusion while validating); `round` is half away from zero computed as `trunc(q + 0.5)` for `q >= 0` and `trunc(q - 0.5)`
otherwise; `quant_dyn` uses scale `max|v| / 127` (1.0 for an all-zero vector) and clips to [-128, 127]; accumulators are exact int32 converted to float32 by
round-to-nearest-even.

## Oracle files and validation ladder

`tools/data/llama32_1b/oracle/` (generated by `tools/scripts/llama32_1b/export_oracle.py`, committed; `README.md` there lists the formats) plus the golden
package. Validate in this order and do not run sweeps before the last step passes:

1. each operator against `golden/recommended.npz` (ln, RMSNorm, SwiGLU, softmax tile), bit-exact;
2. one layer against `oracle/layers_p0.npz` (residual after every layer, and every intermediate of layers 1 and 8), bit-exact;
3. full-model logits against `oracle/logits_<i>.npy` for the five prompts in `prompts.json` (four short, one 80-token), bit-exact on all 128,256 logits;
4. per-token nll on the 36 WikiText-2 windows against `oracle/ppl_nll.npz` (`host`), equal to float64 noise; the `fp16` and `w8a8` arrays are the baselines
   (windows of 256 tokens, BOS first, scored tokens are `ids[2..N-1]`).

Baseline numbers to beat or explain (36 windows, 9,144 tokens; filled in by the final run): see `oracle/README.md`.

## Suggested sweeps

Operator ablation (hardware for RMSNorm only, SwiGLU only, attention only, all); ln segments and bits; SwiGLU gain
policy, sigmoid bits, scratch width; RMSNorm mean bits and `inv_rms` bits; attention tile skip, renormalization, static against dynamic scales, score-code
resolution; int8 against float LM head; calibration margin; how often the gate clip at +-7.94 fires on long runs. The aim is to find the cheapest hardware
change that closes most of the gap to the W8A8 baseline (target: within +3% perplexity), which drives the open RTL decisions in the roadmap.

Environment: PyTorch with CUDA; `torch._int_mm` gives exact int8 matmuls (dimensions multiples of 8); scores and the P.V sums are also exact in float32 /
float64 (all partial sums are integers below 2^24 / 2^53). Keep a CPU path for the small tests.

## Cautions for full-model runs

- **Gate outliers.** About 0.002% of gate elements lie beyond +-7.94 and carry 87% of the SwiGLU output energy in layers
  0, 1, 13, 14 and 15; they saturate at the int8 limit. A per-layer gate scale did not help end to end. Log how often
  this happens on the long runs.
- **Evidence base.** The study used 4 short prompts, so token matches are noisy; perplexity is the first full-length measurement.
- **Integer controller math.** The cross-tile steps above are modelled in float; a fixed-point version is unvalidated.
- The study details are in the [accuracy study](accuracy-study.md); the datapath is described in the
  [hardware specification](hardware-spec.md).
