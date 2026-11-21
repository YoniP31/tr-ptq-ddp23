# tools: host-side Python

Scope: reference models, study scripts and test-vector generators. Runs on the host, not on the RISC-V target.
Audience: researchers and firmware engineers. Status: current.

```
tools/
├── infra/       quant.py (INT8 quantization), emit.py (C header emission), tr_math_hw.py (wrapper of the compiled hardware model)
├── models/      vpu_ops.py (bit-exact Llama VPU reference), vpu_softmax_attn.py, llama32_1b.py (W8A8 model),
│                flash_attn.py (CPU attention reference)
├── scripts/
│   ├── llama32_1b/   activation capture, ablation, perplexity, golden vectors, tables, RTL table generator
│   ├── llama_scale/  model images, calibration and reports for Llama-3.2-3B and Llama-3.1-8B
│   ├── cycles/       cycle-count runs (RTL simulation) and the per-token model
│   ├── vpu_precision/tr_vpu_model.py   bit-true Python model of the VPU datapath, imported by the models and the RTL testbench generators
│   └── testgen/      stimulus generators for firmware test apps
├── data/        Llama calibration scales and golden vectors (caches and checkpoints are git-ignored)
└── requirements.txt
```

Run every script from the repository root with `python3`; each locates the root itself. Install once:
`pip install -r tools/requirements.txt`.

## Llama study (`scripts/llama32_1b/`)

Usage, reproduction commands and results: [accuracy study](../docs/llama/accuracy-study.md). Golden vectors for a port:
[handoff](../docs/llama/handoff.md).

| Script | Purpose |
|---|---|
| `gather_activations.py` | capture real activations once (cache is git-ignored) |
| `ablate.py` | operator-level knob ablation |
| `stage_ablation.py` | replace one pipeline stage by exact float |
| `e2e_eval.py` | 16-layer logit check against fp16 |
| `swiglu_gain_study.py` | SwiGLU row-gain realizations |
| `calibrate_llama.py` | static activation scales |
| `test_attn_int.py` | host test of the C integer attention helpers against `models/attn_int.py` |
| `calibrate_fw.py` | static per-head Q/K/V scales for the firmware flow and the BOS K/V entries (`fw_scales.npz`) |
| `export_fw_model.py` | packs the W8A8 model into the DDR image the firmware streams (`fw/model.bin`, layout JSON and header; git-ignored) |
| `eval_fw_e2e.py` | next-token logits of the firmware dataflow on the real model against fp16 (`models/fw_model.py`) |
| `export_golden.py` | golden vectors and tables for a port |
| `export_tables.py` | lookup tables of the shared datapath for `models/fw_torch.py` (sigma, inverse-rms register, exp backbone, softmax ln); `golden/tables_<name>.npz` (`hw`: the frozen design, `tables_hw.npz`) |
| `gen_rom_sv.py` | the table modules of the frozen design as SystemVerilog (`sigma_rom`, the `rsq_unit` table) |
| `prompts.py` | the short prompts of the operator-level study |
| `ppl_prepare.py`, `ppl_ref.py`, `ppl_host_worker.sh` | WikiText-2 windows, fp16 / W8A8 reference perplexity, one host-build perplexity window per cluster job |
| `export_oracle.py` | oracle files of the firmware dataflow (`data/llama32_1b/oracle/`) |
| `calib_static_gain.py` | static per-layer SwiGLU gain exponents at a percentile (leave-one-out row 3b) |
| `loo_report.py` | tables of the leave-one-out study |
| `rms_round_check.py` | operator-level effect of the rounding in the RMSNorm apply |
| `export_tables_sm_q46.py`, `sm_q46_check.py`, `sm_q46_report.py` | the Q4.6 ln-to-exp softmax variant (model only): tables, checks, report |
| `test_fw_torch.py` | `models/fw_torch.py` against the per-token predictor `models/fw_model.py` on a short prompt: logits must be bit-identical |
| `ablate_ppl.py` | WikiText-2 perplexity of every operator combination and single-stage probe in the firmware dataflow (needs a GPU for speed; `docs/llama/accuracy-study.md#operator-ablation-on-the-gpu`) |
| `diag_rms.py` | error of the RMSNorm inverse-rms register per row, by mean-square index and by layer |

## Larger models (`scripts/llama_scale/`)

| Script | Purpose |
|---|---|
| `export_image.py` | DDR image of a W8A8 checkpoint from its `config.json` (tied or untied head), patching of the static scales, SHA-256 |
| `calib_scales.py` | per-head static q, k, v scales and the BOS K/V entries on calibration windows |
| `scale_report.py` | per-model perplexity tables against each model's R0 with paired standard errors |
| `probe_rms.py` | fraction of RMSNorm input rows beyond the output code range, per layer and site |
| `host_window.sh`, `torch_windows.py` | one perplexity window on the host build of a model, and the same windows in `fw_torch`, for the bit-exactness check |

## Cycle counts (`scripts/cycles/`)

`cy_env.sh` and `cy_run2.sh` (environment and simulation of a compiled `llama_cycles_test` / `llama_layer_ddr_test` image), `gen_ddr_hex.py` (DDR image of the
cycle app), `cycle_model.py` (per-token estimate). Procedure and results: [cycle counts](../docs/llama/cycle-counts.md).

`scripts/check_doc_links.py` checks the relative links of all Markdown files.

## Firmware test data (`scripts/testgen/`)

| Script | Target app | Produces |
|---|---|---|
| `gen_llama_rmsnorm.py` | `apps/llama_rmsnorm_test` | `weights.h` from the Llama golden package |
| `gen_llama_layer.py` | `apps/llama_layer_test` | `weights.h` (small layer, tokens, expected outputs) from `models/layer_fw.py` |
| `gen_llama_attention.py` | `apps/llama_attention_test` | `weights.h` (int8 Q/K/V, multipliers, expected output) from `models/attn_int.py` |
| `gen_llama_attn.py` | `apps/llama_attn_test` | `weights.h` (scores, values, expected output) from `models/attn_int.py` |
| `gen_llama_softmax.py` | `apps/llama_softmax_test` | `weights.h` (tiles, probabilities, z) from the golden package |
| `gen_llama_swiglu.py` | `apps/llama_swiglu_test` | `weights.h` (inputs and checksums) from the golden package |

## Models and infrastructure

- `infra/quant.py`: symmetric INT8 quantization and requantizer multiplier/shift derivation.
- `infra/emit.py`: formats NumPy arrays into C headers.
- `infra/tr_math_hw.py`: ctypes wrapper of the compiled C++ model in `src/ips/tr_ptq/emulation/`.
- `models/layer_fw.py` and `models/fw_model.py` are the bit-exact predictors of the firmware (one layer, whole model); `models/attn_int.py` is the integer attention.
- `models/fw_torch.py` is the same dataflow as batched PyTorch for all positions of many windows (bit-identical to the numpy predictor on CPU and, with tensor divisors, on CUDA); every operator can be switched to its exact float counterpart or to a single-effect probe.
- `models/vpu_ops.py` is the reference the RTL and the GPU port follow; see the [hardware spec](../docs/llama/hardware-spec.md).

The packages are plain importable modules; the scripts add `tools/` to `sys.path`.
