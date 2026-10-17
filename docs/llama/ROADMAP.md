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
| Host and firmware sequences for the three operators | RMSNorm (`tr_rmsnorm_row`) SwiGLU (`tr_swiglu_row`) and the softmax tile (`tr_softmax_tile`) done, bit-exact in full-SoC simulation; integer CPU attention steps (`tr_attn_*`) done and bit-exact against `models/attn_int.py`; remaining: per-head requantization to int8, multi-head and GQA loops, one full layer | [apps](../platform/apps.md#llama_rmsnorm_test) |
| Integer controller math (CPU side of softmax) | done for one head and row (+0.4 to 0.5 pt RMSE over the float orchestration, about 3% against exact attention) | [apps](../platform/apps.md#llama_attn_test) |
| End-to-end study driven by the bit-exact models | not started | |
| ViT and GELU | removed from this branch; frozen on `ISCAS-20261013` | [overview](overview.md#branches-and-tags) |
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
4. Update the MX variants.
5. Measure the command overhead from item 1, then decide whether the tile loops move into the controller.

## Open decisions

| Decision | Options |
|---|---|
| `FALLBACK` | realize in RTL, or retire (saves little against a 0.017 correlation loss) |
| Unified shift-round-saturate path in `vecmul_out_cast` | build it (about 1.5% of the chip), or leave |
