# Llama on the VPU: roadmap

Status: frozen on 2026-11-21 (tags in [overview](overview.md#branches-and-tags)). This page records the final state and what was left open; detail lives in the linked pages.

## Final state

| Workstream | State | Detail |
|---|---|---|
| Software reference and accuracy study | done | [accuracy study](accuracy-study.md) |
| RTL: shared ln, RMSNorm (reciprocal-sqrt unit, 12-bit Q6.6 code), SwiGLU (64-entry sigma, 12-bit code), softmax tile | done, bit-exact against the golden models (all `verify_block` regressions) | [hardware spec](hardware-spec.md) |
| Timing and area, `tr_soc_top_int` at 3.3 ns (65 nm) | met; 180,303 cell area, VPU 46,679 (RTL `353d5e4`) | [synthesis](synthesis-results.md) |
| Shared VPU against dedicated and divider-based operator blocks | area, timing and energy per tile at the same flow | [operator comparison](standalone-comparison.md) |
| FPGA fit (Cyclone IV E) | SoC 67,106 LEs, 10 MHz system clock met; VPU alone 5,004 LEs, 62 MHz | [synthesis](synthesis-results.md#fpga-fit-cyclone-iv-e) |
| Perplexity | against each model's own W8A8 dataflow, 300 windows of 256 tokens: 1B +1.80%, 3B +1.61%, 8B +2.44%; 4 windows of 2048 tokens: +2.07%, +1.60%, +2.38%; inside the +3% target | [accuracy study](accuracy-study.md#validation-on-llama-32-3b-and-llama-31-8b) |
| Firmware: operator sequences, integer attention, one decoder layer, embedding and LM head (`tr_llama_layer`, `tr_llama_head`) | done; bit-exact in RTL simulation (small layer, weights in TCM and in DDR) and on the host build at full size | [apps](../platform/apps.md#llama_layer_test), [host build](../platform/host_build.md) |
| Model image and calibration (`export_fw_model.py`, `calibrate_fw.py`; `llama_scale/` for 3B and 8B) | done | [tools](../../tools/README.md) |
| Cycle counts | measured in RTL simulation per command and per layer; per-token estimate | [cycle counts](cycle-counts.md) |
| ViT, GELU, MX variant | not in this branch; frozen on `ISCAS-20261013` and the TR-PTQ ISCAS tags | [overview](overview.md#branches-and-tags) |

## Milestones

- [x] M0 Python reference of the datapath and operator-level study
- [x] M1 End-to-end accuracy on a production W8A8 checkpoint (`RECOMMENDED`: 0.9687 logit correlation on 4 prompts)
- [x] M2 Shared `tr_ln_alu` (piecewise-linear) in RTL
- [x] M3 Tiled RMSNorm, two-pass SwiGLU and softmax tile with `z` in RTL, each against a golden model
- [x] M4 Synthesis closes 3.3 ns on `tr_soc_top_int`
- [x] M5 Firmware runs a full Llama layer: bit-exact in RTL simulation at small size and on the host at full size
- [x] M7 Perplexity on full models: 1B, 3B and 8B inside +3% of W8A8 at 256 and 2048 tokens
- [ ] M6 End-to-end evaluation with RTL-equivalent operators on 20 to 50 prompts, all positions (superseded by M7)

## Left open

| Item | Note |
|---|---|
| Board run | a short prompt on the FPGA, compared bit for bit with the host build (needs a board with enough DDR and a fast loading path) |
| Speed | weight staging by the CPU dominates the time per token ([cycle counts](cycle-counts.md)); a DMA from DDR into the accelerator SRAM in the tile layout, and a core with an FPU, are the levers |
| Literature comparison, tier A | our operator models inside the fp16 HF models (Llama-2-7B, Llama-3-8B, Llama-3.1-8B), as the papers report them ([literature](literature.md)) |
| Full test set, fp16 baselines | the perplexity tables use 300 windows of 256 tokens and 4 of 2048, against each model's W8A8 dataflow; no fp16 reference for 3B and 8B |
| Remaining 8B RMSNorm cost | +1.65% alone at Q6.6; 12-bit resolution or the reciprocal-sqrt register, not isolated |
| Clock sweep | Genus stops at zero slack, so the 3.3 ns runs show no margin; `run_sweep.tcl` was not run on the frozen RTL |
| Hardware normalization | whether the Genus cell area is in um^2 or library units; 28 nm or NAND2-equivalent comparison with published designs |
| Unified shift-round-saturate path in `vecmul_out_cast` | about 1.5% of the chip; not built |
