# Llama on the VPU: reproducing the results

Scope: how to regenerate every number of the frozen design, from the checkpoint to the synthesis report. Audience: anyone who wants to re-run or extend the work.
Status: current for RTL `353d5e4` (the frozen design). Commands run from the repository root unless stated. The results themselves are in the linked pages; this page only says how to get them.

## Which revision

| Part | Where | Revision |
|---|---|---|
| This repository (models, firmware, tools, docs) | branch `LLAMA-20261121`, tag `llama-freeze-20261121` | see [overview](overview.md#branches-and-tags) |
| RTL (`src/ips/tr_ptq`, submodule) | TR-PTQ tag `tr-vpu_rtl-LLAMA-20261121` | `git submodule update --init` |
| Synthesis flow and reports | TR-PTQ tag `tr-vpu_synthesis-LLAMA-20261121` | |

## Result to command

| Result | Where it is | How to reproduce |
|---|---|---|
| Perplexity of the whole path, per operator, 1B / 3B / 8B | [accuracy study](accuracy-study.md#validation-on-llama-32-3b-and-llama-31-8b) | [Perplexity](#perplexity) |
| Leave-one-out and leave-one-in | [accuracy study](accuracy-study.md#contribution-of-each-part-leave-one-out) | [Leave-one-out](#leave-one-out) |
| RMSNorm output range, Q5.7 / Q6.6 / Q7.5 | [accuracy study](accuracy-study.md#output-range-of-the-rmsnorm-code) | [Diagnosis](#rmsnorm-output-range) |
| Q4.4 against Q4.6 interface | [accuracy study](accuracy-study.md#ln-to-exp-interface-precision-q44-against-q46) | [Interface precision](#interface-precision) |
| Firmware equals the model (bit-exact) | [accuracy study](accuracy-study.md#end-to-end-check-firmware-on-the-host-model) | [Host build](#host-build-check) |
| RTL equals the golden models | [hardware spec](hardware-spec.md) | [RTL regressions](#rtl-regressions) |
| Cycle counts, time per token | [cycle counts](cycle-counts.md) | commands in that page |
| 65 nm timing, area, power | [synthesis results](synthesis-results.md) | [Synthesis](#synthesis) |
| Dedicated-block comparison | [standalone comparison](standalone-comparison.md) | [Synthesis](#synthesis) |
| FPGA fit and power | [synthesis results](synthesis-results.md#fpga-fit-cyclone-iv-e) | [FPGA](#fpga) |

## Setup

```
pip install -r tools/requirements.txt
```

Perplexity runs need a GPU (the 8B model does not fit an 8 GB card and runs layer-major with `--stream`). The checkpoints are the RedHat AI W8A8 releases (revisions in the [accuracy study](accuracy-study.md#validation-on-llama-32-3b-and-llama-31-8b)); the WikiText-2 test text is tokenized by `ppl_prepare.py` (its docstring names the source file). Checkpoints, activation caches and result directories are git-ignored.

## Perplexity

```
python3 tools/scripts/llama32_1b/ppl_prepare.py 300 256 windows_300.npy        # 300 windows of 256 tokens
python3 tools/scripts/llama32_1b/ppl_prepare.py 4 2048 windows_2048.npy        # 4 windows of 2048 tokens
python3 tools/scripts/llama_scale/export_image.py export --ckpt <checkpoint dir> --out <fw dir>
python3 tools/scripts/llama_scale/calib_scales.py --fw <fw dir> --tables tools/data/llama32_1b/golden/tables_hw.npz \
    --windows tools/data/llama32_1b/ppl/windows_cal100.npy --n 32 --out scales.npz [--stream]
python3 tools/scripts/llama_scale/export_image.py patch --out <fw dir> --scales scales.npz
python3 tools/scripts/llama32_1b/ablate_ppl.py --variants core [--stream]        # on windows_300.npy
python3 tools/scripts/llama32_1b/ablate_ppl.py --variants skip2048 [--stream]    # on windows_2048.npy
python3 tools/scripts/llama_scale/scale_report.py                                # the tables
```

`export_image.py` reproduces the 1B image byte for byte from its `config.json`. Image hashes (SHA-256 of `model.bin`): 3B `5a78ea37...5198`, 8B `4440332c...8bf5`. Data: `tools/data/llama32_3b/`, `tools/data/llama31_8b/` (`ppl/`, `scales.npz`), 1B rows in `tools/data/llama32_1b/ppl/`. The tables of the frozen design are `tools/data/llama32_1b/golden/tables_hw.npz` (`export_tables.py hw`).

## Leave-one-out

```
python3 tools/scripts/llama32_1b/calib_static_gain.py --fw <fw dir> --tables tools/data/llama32_1b/golden/tables_hw.npz \
    --windows tools/data/llama32_1b/ppl/windows_cal100.npy --out e.npy               # static gain exponents (row 3b; see static_q66/)
python3 tools/scripts/llama32_1b/ablate_ppl.py --variants loo+loo_app+loo_in+loo_gain \
    [--alt seg1=tables_hw_ln_segments1.npz] [--static name=e.npy ...]                  # on windows_300.npy
python3 tools/scripts/llama32_1b/loo_report.py <out_dir> [markdown_file] [skip2048_dir]   # the tables
```

Results are written to `tools/data/llama32_1b/ppl/q66_loo300/`. The rounding effect at the operator level: `rms_round_check.py`.

## RMSNorm output range

```
python3 tools/scripts/llama_scale/probe_rms.py <fw> <tables> <windows> <n> <out.json> [device] [--stream]
python3 tools/scripts/llama32_1b/ablate_ppl.py --variants ln2layers | ln1layers | rmsrange
```

The Q5.7 column needs the tables of the Q5.7 code (`tables_hw.npz` before commit `8205d34`); the `rmsrange` rows set the code width per row.

## Interface precision

```
python3 tools/scripts/llama32_1b/export_tables_sm_q46.py                          # tables_hw_sm_q46.npz
python3 tools/scripts/llama32_1b/sm_q46_check.py                                  # checks and operator-level errors
python3 tools/scripts/llama32_1b/ablate_ppl.py --fw <fw> --tables <tables_hw.npz | tables_hw_sm_q46.npz> \
    --windows <windows_300.npy | windows_2048.npy> --out <dir> --device cuda --variants smq [--n 300] [--stream]
python3 tools/scripts/llama32_1b/sm_q46_report.py "<label>=<dir_q44>,<dir_q46>" ...   # the table
```

## Host build check

The firmware compiled for the host (`-DTR_HOST_MODEL`) against the model:

```
cd src/ips/pulpenix_sw/host && make test && make llama          # the eight firmware tests, then build/llama_host
python3 tools/scripts/llama32_1b/test_fw_torch.py 12 hw          # fw_torch against fw_model: bit-identical logits
bash tools/scripts/llama32_1b/ppl_host_worker.sh <out_dir> <index> <tokens...>    # one perplexity window on the host build
```

Windows longer than 1024 tokens need `make BUILD=build_long EXTRA=-DTR_ATTN_MAX_SEQ=2112 llama` and `LLAMA_HOST=<that binary>`. Details: [host build](../platform/host_build.md).

## RTL regressions

In the RTL repository: `cd workspace; python3 ../verification/verify_block.py <block>` (Cadence Xcelium), bit-exact against the C++ golden models in `emulation/`. See the RTL repository's `docs/verification.md`. The firmware tests in RTL simulation: [apps](../platform/apps.md), [build and run](../platform/build_and_run.md).

## Synthesis

In the TR-PTQ repository at the synthesis tag (Cadence Genus 25.12, 65 nm library, `ss_typical_max_0p90v_125c`, clock 3.3 ns; the setup is in that branch's README): `scripts/run_soc_top.sh` for the top level, `scripts/run_comparison.sh` and `scripts/summarize_comparison.py` for the operator comparison. Raw reports are in `reports/`, the generated comparison tables in `reports/operator_comparison.md`.

## FPGA

Quartus Prime 21.1.0 Lite, device EP4CE115F23I7: projects `fpga/gen` (SoC) and `fpga/tr_nonlinear_vpu_standalone` (VPU alone); flow and power analysis in [FPGA synthesis](../platform/fpga_synthesis.md). The power figures are PowerPlay vectorless estimates.
