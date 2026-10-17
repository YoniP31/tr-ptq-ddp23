# Llama on the VPU: handoff for the GPU port

Scope: what a second implementation (for example CUDA, for perplexity runs on full models) needs, and what it must
reproduce. Audience: the engineer porting the datapath. Status: package complete; the perplexity runs are the port's job.

## Specification

Read `tools/models/vpu_ops.py` as pseudocode: plain integer pipelines, one function per operator, every knob visible
where it is used. `RECOMMENDED` is the configuration to port.

| Function | Operator |
|---|---|
| `ln_unit(x, op_bits, K)` | the shared logarithm unit |
| `rmsnorm(x, gamma, K)`, `rms_trace(x_code, K)` | RMSNorm (`rms_trace` returns the scalar chain: sum, mean, ln, `inv_rms`) |
| `swiglu(gate, up, K)`, `swiglu_silu(gate, K)` | SwiGLU (returns int8 outputs and the row gain) |
| `vpu_softmax_attn.softmax_hw_ex_vec`, `attention_vpu` | the N=8 softmax tile and the CPU-orchestrated attention |

Tables the port needs (all in the golden files): `exp_raw[256]` (exp product for d = -128..127), `sigma[256]`
(SwiGLU sigmoid per int8 gate code), `recip[241]` (RMSNorm growth reciprocal), `ln16[65536]` (softmax ln table).

## Golden vectors

`tools/data/llama32_1b/golden/{recommended,fallback}.npz`; the knob set is stored as JSON in each file.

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

## Cautions for full-model runs

- **Gate outliers.** About 0.002% of gate elements lie beyond +-7.94 and carry 87% of the SwiGLU output energy in layers
  0, 1, 13, 14 and 15; they saturate at the int8 limit. A per-layer gate scale did not help end to end. Log how often
  this happens on the long runs.
- **Evidence base.** The study used 4 short prompts, so token matches are noisy; perplexity is the first full-length measurement.
- **Integer controller math.** The cross-tile steps above are modelled in float; a fixed-point version is unvalidated.
- The study details are in the [accuracy study](accuracy-study.md); the datapath is described in the
  [hardware specification](hardware-spec.md).
