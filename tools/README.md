# tools: host-side Python

Scope: reference models, study scripts and test-vector generators. Runs on the host, not on the RISC-V target.
Audience: researchers and firmware engineers. Status: current.

```
tools/
├── infra/       quant.py (INT8 quantization), emit.py (C header emission), tr_math_hw.py (wrapper of the compiled hardware model)
├── models/      vpu_ops.py (bit-exact Llama VPU reference), vpu_softmax_attn.py, llama32_1b.py (W8A8 model),
│                flash_attn.py (CPU attention reference)
├── scripts/
│   ├── llama32_1b/   activation capture, ablation, end-to-end check, golden vectors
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
- `models/vpu_ops.py` is the reference the RTL and the GPU port follow; see the [hardware spec](../docs/llama/hardware-spec.md).

The packages are plain importable modules; the scripts add `tools/` to `sys.path`.
