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
| Perplexity on full models (GPU port) | with the porting engineer | [handoff](handoff.md) |
| Host and firmware sequences for the three operators | RMSNorm done (`tr_rmsnorm_row`, 9 rows bit-exact in full-SoC simulation); SwiGLU, softmax next | [apps](../vit/apps/README.md#llama_rmsnorm_test) |
| Integer controller math (CPU side of softmax) | not started | |
| End-to-end study driven by the bit-exact models | not started | |
| ViT firmware compatibility | decision open | [limitations](hardware-spec.md#limitations) |
| MX variants | not started | |

## Milestones

- [x] M0 Python reference of the datapath and operator-level study
- [x] M1 End-to-end accuracy on a production W8A8 checkpoint: `RECOMMENDED` 0.9687, `FALLBACK` 0.9513
- [x] M2 Shared `tr_ln_alu` (piecewise-linear) in RTL
- [x] M3 Tiled RMSNorm, two-pass SwiGLU and softmax tile with `z` in RTL, each against a golden model
- [x] M4 Synthesis closes 3.3 ns on `tr_soc_top_int`
- [ ] M5 Firmware runs one full Llama layer on the platform
- [ ] M6 End-to-end evaluation with RTL-equivalent operators on 20 to 50 prompts, all positions
- [ ] M7 Perplexity on full models

## Next

1. Firmware: write the host sequences for RMSNorm, SwiGLU and the softmax tile, and the CPU flash-attention steps.
2. Integer version of the CPU steps (log-sum-exp, rescale, P times V), checked against the float model.
3. End-to-end study with real activations pushed through the RTL testbenches and the golden models (M6).
4. Decide the ViT firmware path (port to the tiled sequence, or add a compatibility command) and update the MX variants.
5. Measure the command overhead from item 1, then decide whether the tile loops move into the controller.

## Open decisions

| Decision | Options |
|---|---|
| ViT firmware | port to commands `0x07`, `0x09`, `0x0A` with `RMS_LOG2N = 3` and the GELU build, or add command `0x03` back |
| `FALLBACK` | realize in RTL, or retire (saves little against a 0.017 correlation loss) |
| Unified shift-round-saturate path in `vecmul_out_cast` | build it (about 1.5% of the chip), or leave |
