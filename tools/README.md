# `tools/` — host-side Python for models, test vectors & weight prep

Everything here runs on the host (not the RISC-V target). It produces the C
headers, test vectors, and DDR weight images that the firmware apps consume.

```
tools/
├── infra/                 shared library: quantization (quant.py), C emission (emit.py),
│                          compiled hardware-model wrapper (tr_math_hw.py)
├── models/                INT8 reference models in NumPy (rmsnorm, flash_attn, vit_block, vit_tiny) and the
│                          Llama VPU reference (vpu_ops, vpu_softmax_attn, llama32_1b)
├── scripts/
│   ├── vit_tiny/          ViT-Tiny inference weight pipeline      → vit_inference app
│   ├── vit_accuracy/      ViT-Tiny INT8 accuracy investigation    (diagnostics, not part of the build)
│   ├── testgen/           per-unit-test stimulus generators       → *_test apps
│   ├── llama32_1b/        Llama-3.2-1B study: activation capture, ablation, end-to-end check, golden vectors
│   ├── vpu_precision/     tr_nonlinear_vpu numerical model, frozen constants, error tables
│   └── vpu_precision_archive/   earlier VPU precision analysis rounds (v1-v4), frozen for provenance
├── data/                  generated outputs (mostly git-ignored — see data/README.md)
├── requirements.txt       numpy, Pillow (enough for everything except re-exporting weights)
└── requirements-export.txt  + torch/timm/torchvision (export_vit_tiny, calibrate_vit_tiny, prepare_accuracy_set)
```

Run every script from the repo root with `python3` (each locates the repo root
itself, so the working directory does not matter). Install deps once:
`pip install -r tools/requirements.txt` (add `-r tools/requirements-export.txt` only to re-export/re-calibrate weights).

---

## Which script for which app?

### `scripts/testgen/` — unit-test stimulus → `*_test` apps

Each generator writes a `weights.h` (or test vectors) into its target app and
holds the matching NumPy **reference** used by `compare.py`.

| Script | Target app | Produces |
|--------|-----------|----------|
| `gen_rmsnorm_test.py` | `apps/rmsnorm_test` | `weights.h` + reference |
| `gen_llama_rmsnorm.py` | `apps/llama_rmsnorm_test` | `weights.h` from the Llama golden package |
| `gen_flash_attn.py`   | `apps/flash_attn_test` | `weights.h` + reference |
| `gen_vit_block.py`    | `apps/vit_block_test` | `weights.h` + reference |
| `gen_multi_block.py`  | `apps/multi_block_test` | `weights.h` + reference |
| `compare.py`          | (driver) | diff a sim log against `gen_<model>.py`'s reference |

```bash
python3 tools/scripts/testgen/gen_vit_block.py          # regenerate weights.h
python3 tools/scripts/testgen/compare.py vit_block <sim_log>   # check sim output
```

### `scripts/vit_tiny/` — full ViT-Tiny inference → `apps/vit_inference`

The weight pipeline, in order. Most runs only need the last two steps; use the
wrapper unless you are re-exporting or re-calibrating.

| Step | Script | Produces |
|------|--------|----------|
| 1 | `export_vit_tiny.py` | `data/vit_tiny/weights_int8/*.npy`, `weights_float/`, `weight_scales.py` |
| 2 | `calibrate_vit_tiny.py` | `data/scales.h`, `data/scales.py` (per-layer requantizer scales) |
| 3 | `pack_weights.py` | `data/vit_tiny/weights.bin`, `data/weight_layout.h` (DDR address macros) |
| 4 | `gen_ddr_sim_mem.py` | `apps/vit_inference/ddr_sim_mem.hex` (`$readmemh` DDR image) |
| — | `gen_ddr_hex.py`, `reformat_hex16.py` | `weights_hex.txt` for the slow UART-load path, and its 16-bytes-per-line reformat (FPGA-with-pyshell only) |
| — | `gen_image.py`, `prepare_accuracy_set.py` | INT8 patch stream for one image; labeled ImageNet pool for `fpga/pyshell/run_accuracy_batch.py` |

**Wrapper** (do this before simulating `vit_inference`):

```bash
tools/scripts/vit_tiny/prepare_vit_weights.sh          # steps 3–4 (weights already exported)
tools/scripts/vit_tiny/prepare_vit_weights.sh --full   # steps 1–4 (re-export + re-calibrate; needs PyTorch)
```

See [`../docs/vit/apps/vit_inference.md`](../docs/vit/apps/vit_inference.md) for how the firmware
consumes these and the DDR addressing details.

### `scripts/vit_accuracy/` — why was ViT-Tiny INT8 accuracy 0%, and what fixes it

Investigation scripts, not part of the build. They share loaders through `_common.py`
and are described in [`../docs/vit/accuracy-findings.md`](../docs/vit/accuracy-findings.md).

| Script | Question it answers |
|--------|---------------------|
| `layer_diagnostic.py` | per-block float-vs-INT8 correlation: where does accuracy collapse? |
| `block_internals_diagnostic.py` | which operation *inside* one block does the damage? |
| `leave_one_out.py` | substitute one stage at a time with exact float: which stage matters? |
| `per_channel_probe.py` | is INT8 viable with per-channel activation scales? (yes: 42/50) |
| `reintroduce_ops.py` | put the real hardware operators back one at a time on that foundation |
| `test_qkv_split.py` | does a separate Q/K/V scale help? |
| `eval_calibration.py`, `calib_images.py` | accuracy / RMSNorm-collapse harness on a synthetic calibration set |
| `deep_debug_reference.py` | reference values for the firmware's `TR_DEEP_DEBUG` dump |

### `scripts/vpu_precision/` — tr_nonlinear_vpu numbers for the paper

`tr_vpu_model.py` is the bit-true Python model of the VPU (GELU, RMSNorm, Softmax, any
Q-format; bit-exact to the compiled hardware model at Q4.4). `gen_final.py` builds the
frozen constants, the error tables and the summary:

```bash
python3 tools/scripts/vpu_precision/gen_final.py all        # constants, errors, summary
tools/scripts/vpu_precision/run_rtl_checks.sh               # RTL logs the summary needs (Xcelium)
```

`ibert_function_accuracy.py` runs the same error-table sweep against the I-BERT
baseline units (`ibert_gelu`/`ibert_softmax`/`ibert_rmsnorm`) for a direct
accuracy comparison against `tr_vpu_model.py`.

Tracked deliverables are in `vpu_precision/results/` (`FINAL_SUMMARY.md`,
`final_error_{inrange,sigma16,outlier}.csv`); everything else lands in the ignored
`vpu_precision/out/`. The RTL testbench golden generators
(`src/ips/tr_ptq/tb_soc/tr_nonlinear_vpu/gen_vpu_golden.py`, `gen_outlier_rtl_check.py`)
import `tr_vpu_model.py` from here. `vpu_precision_archive/` holds the earlier analysis
rounds (`precision_sweep`, `precision_analysis`, `_v2`-`_v4`, `hw_function_accuracy`,
`gelu_retune_experiment`, `gen_post_rtl_error_table`); their outputs are regenerable
into an ignored `out/` there.

---

### `scripts/llama32_1b/` and the Llama models: Llama-3.2-1B on the VPU

The Python reference of the VPU datapath (`models/vpu_ops.py`) and the study scripts. Usage, reproduction commands
and results: [`../docs/llama/accuracy-study.md`](../docs/llama/accuracy-study.md); the golden vectors for a port:
[`../docs/llama/handoff.md`](../docs/llama/handoff.md).

| Script | Purpose |
|---|---|
| `gather_activations.py` | capture real activations once (cache is git-ignored) |
| `ablate.py` | operator-level knob ablation |
| `stage_ablation.py` | replace one pipeline stage by exact float |
| `e2e_eval.py` | 16-layer logit check against fp16 |
| `swiglu_gain_study.py` | SwiGLU row-gain realizations |
| `export_golden.py` | golden vectors and tables for a port |

---

## `infra/` and `models/`

- **`infra/quant.py`** — symmetric INT8 quantization, requantizer mult/shift derivation.
- **`infra/emit.py`** — formats NumPy arrays into C `weights.h` headers.
- **`models/`** — bit-accurate NumPy references for each hardware op; imported by
  the `testgen/` generators and by `vit_tiny/` calibration. The firmware is
  validated against these via `compare.py`.

Both are plain importable packages; the scripts add `tools/` to `sys.path`.

---

## Outputs & version control

Generated artifacts live under `data/` and are mostly git-ignored (see
[`data/README.md`](data/README.md)). The committed, build-critical outputs are
the small C/Python headers the firmware and references include:
`data/scales.h`, `data/weight_layout.h`, `data/scales.py`,
`data/vit_tiny/weight_scales.py`. Large regenerable data (`*.npy`, `weights.bin`,
`*.hex`, `weights_float/`) is ignored and rebuilt with the scripts above.