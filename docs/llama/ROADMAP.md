# Llama on the VPU: roadmap

Status as of 2026-10-17. Detail lives in the linked pages; this page only tracks state.

## State

| Workstream | State | Detail |
|---|---|---|
| Software reference and accuracy study | done | [accuracy study](accuracy-study.md) |
| RTL: shared ln, RMSNorm, SwiGLU, softmax tile | done, bit-exact against the golden models | [hardware spec](hardware-spec.md) |
| Timing, `tr_soc_top_int` at 3.3 ns | met | [synthesis](synthesis-results.md) |
| Area, `tr_soc_top_int` | 178,000 (VPU 46,706) | [synthesis](synthesis-results.md) |
| Golden package for the GPU port | done | [handoff](handoff.md) |
| Perplexity | first reading done with the host build: WikiText-2, 36 windows of 256 tokens: fp16 25.07, W8A8 exact 25.65, hardware 28.13 (+12.2% over fp16, +9.7% over W8A8); full-length runs and sweeps are the GPU port's job | [accuracy study](accuracy-study.md#perplexity), [handoff](handoff.md) |
| Firmware: operator sequences, integer attention, one decoder layer, embedding and LM head (`tr_llama_layer`, `tr_llama_head`) | done; bit-exact in RTL simulation (small layer, weights in TCM and in DDR) and on the host at full size | [apps](../platform/apps.md#llama_layer_test), [host build](../platform/host_build.md) |
| Model image and calibration (`export_fw_model.py`, `calibrate_fw.py`) | done: 1.76 GB DDR image, static per-head scales, BOS K/V | [tools](../../tools/README.md) |
| End-to-end on the real model in the firmware dataflow | done on the host: correlation 0.9714 against fp16 on 4 prompts, 4/4 next tokens; all 128,256 logits bit-identical between the C firmware and the Python predictor | [host build](../platform/host_build.md) |
| Speed on the platform | not measured on a board; about 240 cycles per weight tile from DDR, about 0.5 G cycles per layer and token | [host build](../platform/host_build.md#speed) |
| ViT and GELU | removed from this branch; frozen on `ISCAS-20261013` | [overview](overview.md#branches-and-tags) |
| MX variants | not started | |

## Milestones

- [x] M0 Python reference of the datapath and operator-level study
- [x] M1 End-to-end accuracy on a production W8A8 checkpoint: `RECOMMENDED` 0.9687, `FALLBACK` 0.9513
- [x] M2 Shared `tr_ln_alu` (piecewise-linear) in RTL
- [x] M3 Tiled RMSNorm, two-pass SwiGLU and softmax tile with `z` in RTL, each against a golden model
- [x] M4 Synthesis closes 3.3 ns on `tr_soc_top_int`
- [x] M5 Firmware runs a full Llama layer: bit-exact in RTL simulation at small size and on the host at full size (the board run is open)
- [ ] M6 End-to-end evaluation with RTL-equivalent operators on 20 to 50 prompts, all positions
- [ ] M7 Perplexity on full models (first reading on 36 short windows: +12.2% over fp16; sweeps and long windows open)

## Next

1. Commit and stabilize the full-layer work; run the remaining prompts and long prompts through the host build.
2. Board run of a short prompt, compared bit for bit with the host build (needs a board with enough DDR and a fast loading path).
3. Speed: DMA from DDR into the accelerator SRAM instead of CPU staging; measure command overhead; decide whether tile loops move into the controller.
4. Operator breakdown of the perplexity gap and the sweeps (GPU port, `docs/llama/handoff.md`); decide the RTL changes that close it (target within +3% of the W8A8 baseline).
5. Update the MX variants.

## Open decisions

| Decision | Options |
|---|---|
| `FALLBACK` | realize in RTL, or retire (saves little against a 0.017 correlation loss) |
| Unified shift-round-saturate path in `vecmul_out_cast` | build it (about 1.5% of the chip), or leave |
