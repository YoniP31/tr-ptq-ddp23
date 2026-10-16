# Plan: From ViT-Tiny to a Quantized LLaMA Model on FPGA

> **Current, corrected summary of the nonlinear-operator work (config knobs, per-operator accuracy, RTL changes, handoff): [llama_hw_summary.md](llama_hw_summary.md).** This document is the chronological record, including dead ends and one superseded RMSNorm analysis (see the correction notes in §8).

## 0. Goal

Run a quantized LLaMA-family model (RMSNorm + SwiGLU + grouped-query softmax
attention) on the PULPenix XBOX accelerator, on real FPGA hardware, as the
thesis's capstone result. Unlike ViT-Tiny — whose checkpoint was
LayerNorm-trained while the hardware is RMSNorm-native, a mismatch documented
in [vit_inference_completion_plan.md](vit_inference_completion_plan.md) as
the dominant source of its accuracy loss — a LLaMA-family model matches the
hardware's existing primitives exactly: `tr_rmsnorm` and `tr_swiglu` are
already-built, already-validated RTL, not workarounds. The architecture
mismatch that cost most of the ViT-Tiny debugging effort does not exist here
by construction.

Path: software PoC first (pure Python/numpy, hardware-faithful golden model,
no FPGA resource constraints), then hardware integration (SwiGLU into the
control path), then FPGA bring-up (where real resource constraints — see
§4 — first bite).

---

## 1. The two reference models

Both already downloaded to `tools/data/llama32_1b/hf_checkpoints/`.

| | Full-precision baseline | INT8 baseline |
|---|---|---|
| Repo | `unsloth/Llama-3.2-1B-Instruct` (ungated mirror of `meta-llama/Llama-3.2-1B-Instruct`; the official repo is license-gated, no token available) | `RedHatAI/Llama-3.2-1B-Instruct-quantized.w8a8` (Neural Magic) |
| Local path | `hf_checkpoints/fp16/` (2.4 GB, bf16) | `hf_checkpoints/int8_w8a8/` (1.9 GB, `compressed-tensors` format) |
| Quantization | — | SmoothQuant (strength 0.7) + GPTQ via `llm-compressor`; weights: symmetric per-channel INT8; activations: dynamic per-token INT8 |
| Published accuracy | — (reference) | 98.7% average recovery vs. full precision across MMLU/ARC-C/GSM8K/HellaSwag/Winogrande/TruthfulQA |

**Role of each:**
- **fp16** is the exact-math reference — plays the same role `forward_float`/`_float_block` played for ViT-Tiny: the thing our hardware-faithful INT8 pipeline is correlated against during debugging.
- **int8_w8a8** is the external sanity check — proof that this architecture tolerates INT8 well in principle, and the accuracy band our own hardware-faithful pipeline should land near. It is not a drop-in for our hardware: it uses *dynamic per-token* activation quantization, while our accelerator uses *static* per-tensor/per-channel `(mult, shift)` fixed-point. We still expect to re-derive our own scales (see §5, Step 4) — but its per-channel *weight* scales can likely be reused directly as a calibration shortcut rather than re-deriving them from the fp16 model from scratch.

**Architecture parameters** (from `config.json`, both checkpoints): `hidden_size=2048`, `intermediate_size=8192` (SwiGLU gate/up/down), `num_hidden_layers=16`, `num_attention_heads=32`, `num_key_value_heads=8` (grouped-query attention, 4 query heads share each KV head), `head_dim=64`, RoPE (`theta=500000`, `llama3` scaling), RMSNorm (`eps=1e-5`), `vocab_size=128256`, tied input/output embeddings. Total params ≈1.24B (≈973M in the 16 transformer layers, ≈263M in the tied embedding table).

---

## 2. Current state — what's reusable vs. what's new

Grounded in a direct read of the RTL/control-path and `tools/` source (not from docs alone).

| Capability | Status | Where |
|---|---|---|
| Streaming INT8 matmul (opcode `0x04`) | ✅ Done, validated (4 shapes tested against scalar reference) | `tr_matmul_ctrl.sv`, [architecture/hardware_matmul.md](architecture/hardware_matmul.md) |
| RMSNorm (opcode `0x03`) | ✅ Done **at N=8**; ❌ **cannot run at LLaMA's N=2048 as built** — see §7, found during Step 2 | `tr_rmsnorm.sv`, `tr_soc_ctrl_int.sv` `RM_P1..RM_P4` |
| Softmax (opcode `0x01`) | ✅ Done | `tr_soc_ctrl_int.sv` `SM_P1..SM_P4` |
| GELU (opcode `0x02`) | ✅ Done, **not needed for LLaMA** (SwiGLU replaces the GELU-MLP) | `tr_soc_ctrl_int.sv` `GL_P1..GL_P3` |
| Flash attention (software) | ✅ Done, bidirectional only | `tools/models/flash_attn.py`, `tr_flash_attn_query` |
| Causal masking | 🟡 Partial — flagged in `roadmap.md` §8.8, `causal` loop-bound change not yet implemented | — |
| SwiGLU datapath | ✅ Done, standalone, validated via `swiglu_test` app | `tr_swiglu.sv` |
| SwiGLU as XBOX accelerator | ✅ Done, but isolated on XLR1 — unreachable from `tr_soc_ctrl_int`'s opcode dispatch | `xbox_xlr_swiglu.sv` |
| SwiGLU opcode in `tr_soc_ctrl_int` | ✅ Done (CMD=`0x05`/`0x06`), bit-exact, wired through `xbox_xlr_trsoc` firmware dispatch | `tr_soc_ctrl_int.sv` `SW_P1..SW_P4` |
| RoPE (rotary position embeddings) | 🔲 Nonexistent, software or hardware (confirmed by repo-wide grep) | — |
| KV cache | 🔲 Nonexistent, design sketch only (`roadmap.md` §8.9) | — |
| Tokenizer / embedding table / LM head | 🔲 Nonexistent | — |
| Per-channel INT8 calibration methodology | ✅ Done and validated on ViT-Tiny; math is model-agnostic, script is ViT-Tiny-specific | `calibrate_vit_tiny.py` |
| FPGA bring-up flow (Quartus, DDR load, JTAG/UART) | ✅ Done, proven end-to-end on ViT-Tiny | [fpga_synthesis.md](fpga_synthesis.md) |
| On-board DDR capacity | 32 MB (fixed board resource) | — see §4, this is the critical constraint for this plan specifically |

---

## 3. Immediate next step (before this plan's phases begin) — ✅ DONE

Completed: CMD=`0x05`/`0x06` added to `tr_soc_ctrl_int`, bit-exact (2048/2048
against the real control path), zero regression on gelu/rmsnorm/softmax/
matmul, wired into `xbox_xlr_trsoc`'s firmware dispatch (catching two real
bugs — CMD=5 never asserting `vpu_out_valid`, and CMD=6 needing no
`a_mat`/dot-product staging — along the way). Kept below as the historical
record of what was planned and why.

1. Add a new opcode (e.g. `0x05`) to `tr_soc_ctrl_int`'s FSM, with pass states that drive `tr_nonlinear_vpu`'s existing crossbar through `tr_swiglu`'s 4 modes (`exp(-α|x|)` → sigmoid-reciprocal → `silu=x·σ(x)` → `y=silu·g`) — the same pattern already used to add RMSNorm (opcode `0x03`) and GELU (opcode `0x02`): new opcode in `IDLE`, new `SW_P1..P4` states, reuse of `tr_exp_alu`/`tr_ln_alu`/`shared_lut_rom`, intermediates staged in `scratch_a`/`scratch_b`.
2. Wire it into `xbox_xlr_trsoc`'s `host_regs[0]` dispatch so it's callable the same way RMSNorm/GELU/matmul already are — this is what makes SwiGLU usable inside a fused block loop instead of requiring a firmware-orchestrated XLR1↔XLR2 handoff per FFN call.
3. Validate bit-true accuracy against a full-precision SwiGLU reference (`silu(gate) * up` in float), using the same methodology already applied to GELU/RMSNorm/Softmax in the ISCAS precision-analysis work (`tools/scripts/vit_tiny/precision_analysis_v3.py` pattern: thousands of random + edge-case vectors, per-format error tables). No model-level work starts until this passes.

This closes the one real gap in "does our hardware have every primitive LLaMA needs" — everything else in the table above is either done or a software-only task.

---

## 4. Critical open risk: on-board DDR capacity vs. model size

This is new — it never came up for ViT-Tiny and needs a decision before FPGA bring-up (not before the software PoC).

- ViT-Tiny: 5.7M INT8 params ≈ 5.7 MB — fits the 32 MB on-board DDR with headroom. This is why "load all weights into DDR once via JTAG/`slm`, then stream DDR→SRAM per tile" (the existing Phase 6 flow) was never pressure-tested at a larger scale.
- Llama-3.2-1B: ≈973M params in the 16 transformer layers alone (excluding the embedding table) ≈ **973 MB** at INT8 — **~30× over the entire 32 MB DDR budget**, before even counting the ≈263 MB tied embedding/LM-head table. Per-layer transformer weights alone average **≈61 MB/layer** — larger than the *entire* DDR, so even "stream one full layer at a time into DDR" (the natural next step up from today's per-tile DDR→SRAM streaming) does not fit.

This means the existing two-level streaming hierarchy (DDR holds everything, SRAM holds the active tile) cannot directly carry over. Options, needing your decision before FPGA bring-up planning gets concrete (not blocking the software PoC, which runs on a workstation with no such limit):

1. **Three-level streaming**: host storage (disk/SD) → DDR (small rotating window, refilled continuously *during* a matmul, not once per layer) → SRAM tile → compute. Extends the existing CPU-driven DDR streaming pattern one level further, but is new firmware — the current flow assumes DDR is fully pre-loaded before compute starts.
2. **Host-in-the-loop per-tile feeding over the existing UART link**: skip onboard DDR as full-model storage; the host streams weight tiles directly as they're needed. Simpler conceptually, but UART bandwidth may bottleneck throughput (needs a quick back-of-envelope check once Step 1's opcode work is done).
3. **Scale down the FPGA-stage demo**: run the full model in the software PoC (no constraint there), but demonstrate the *FPGA* milestone on a reduced model — fewer resident layers, or a single forward pass (prefill only, no multi-step autoregressive generation) rather than full generation.
4. **Smaller model**: no well-documented LLaMA-architecture checkpoint under ~1B params exists publicly (checked during model selection). A custom-trained-from-scratch tiny RMSNorm+SwiGLU model would shrink this, at the cost of losing the "validated against a known-good published baseline" property from §1.

Recommendation: default to option 1 (extend the existing streaming pattern rather than redesign around it), but this needs your sign-off since it's materially new firmware work, not a parameter tweak. Flagging now so it doesn't surface as a late surprise after the software PoC is otherwise working.

The KV cache (§5, Step 7) is not part of this risk — even at a few hundred tokens of context, cache size per layer is a few MB, well within DDR.

---

## 5. Phased plan

### Step 1 — SwiGLU hardware-faithful Python wrapper
Once §3 passes its precision validation: add `swiglu_hw()` to `tools/infra/tr_math_hw.py`, mirroring how `gelu_hw`/`rmsnorm_hw` wrap the compiled `tr_math_model` reference — so the Python golden model and RTL verification share one implementation, same convention as every other op.

### Step 2 — `tools/models/llama32_1b.py` golden model (software PoC core) — ✅ DONE (end to end, pre-calibration)
New module, analogous to `vit_tiny.py`, built incrementally one hardware-emulation function at a time (introduced + validated against the fp16 checkpoint before moving to the next):
- **Done**: tokenizer + embedding lookup (host-side, no HW function; sanity-checked against the fp16 checkpoint's own tokenizer.json + embed_tokens.weight).
- **Done, with a real finding**: RMSNorm. `rmsnorm_hw()` turned out to be **not directly usable** at LLaMA's N=2048 width — see §7 for the full finding and the proposed RTL fix. `rmsnorm_hw_wide()` (pure Python, same bit-exact `ln_eval`/`exp_eval` primitives, corrected composition) is the working stand-in until that RTL change lands.
- **Done**: Q/K/V projections (`linear_hw()`, wraps `matmul_q`/`quant`, unmodified from ViT-Tiny) — 5/6 content tokens corr 0.998+, BOS worse (inherits the RMSNorm finding above).
- **Done**: RoPE (`compute_llama3_inv_freq`/`rope_cos_sin`/`apply_rope`) — llama3's frequency-smoothing variant, transcribed from the installed `transformers` package source directly (not recalled) since there's no reference buffer in the checkpoint to catch a transcription slip against. Validated via the real invariants (position 0 = identity, rotation preserves per-head norm to float precision), not just "ran without crashing."
- **Done, with two more findings**: causal GQA attention (`flash_attn.py`'s new `causal` flag + `query_pos` param, `gqa_causal_attention_hw()`). See the addendum below Step 3 — both findings are the *same bug class* already found and fixed once this session for ViT-Tiny, re-appearing here.
- **Done**: O-proj + residual, SwiGLU FFN (`swiglu_ffn_hw()`, wrapping the already-built/RTL-verified `swiglu_hw_bestfit` — see §3), completing a full transformer block (block 0) end to end. Validated against the fp16 checkpoint's exact float block output; see the finding below.
- **Done**: full 16-layer chain + final RMSNorm + LM head (`transformer_block_hw()`, `lm_head_hw()`, `load_layer_weights()`) — first end-to-end forward pass, producing a next-token prediction from a real prompt. No patch embedding, no CLS token, no learned positional embeddings (replaced by RoPE) — these ViT-Tiny-specific pieces simply don't carry over. See the finding below — the output exists, but accuracy collapses across depth without calibration, exactly as Step 5 anticipates.

**Finding (not a new bug): FFN-stage correlation looks worse than it is, because it's measured after 8 compounded int8 round-trips.** Full-block `ffn_out`/final-residual correlation for block 0 ranged 0.31–0.96 across test tokens — a large apparent drop from `ffn_h`'s own 0.82–0.92. Investigated three candidate causes directly: int8 saturation in `gate_i8`/`up_i8`/`ffn_h_i8` (negligible, <0.002% of elements), an outlier `W_down` column dominating a few channels (checked column norms — nothing unusual), and upstream attention error compounding forward. Isolating the FFN stage alone — recomputing `x_norm2`/gate/up/SwiGLU/down from the hw pipeline's own `x1` residual instead of chaining the full pipeline's accumulated error — gives `ffn_out` correlation 0.84, much closer to `ffn_h`'s own number. **Conclusion: by block 0's `ffn_out`, there have been 8 quantize/dequantize round-trips (RMSNorm×2, Q, K, V, O, gate, up, down); the full-pipeline numbers are mostly attention's upstream error compounding forward, not a fresh problem in the FFN itself.** This is exactly what Step 5's calibration pass exists to address — not pursued further here, per the standing plan to finish all of Step 2's primitives before revisiting fixes.

**Finding: chained across all 16 layers, accuracy collapses well before the output — expected, and the main evidence that Step 5 (calibration) is not optional.** `transformer_block_hw()` (new: one full block, taking the previous block's own hw output as input, calibrated with a LOCAL oracle scale re-derived from the exact float math applied to that actual hw input — not a separate all-exact reference, so block composition correctness stays isolated from calibration quality even as error accumulates) was run for all 16 layers back to back on `"The capital of France is"`, followed by `lm_head_hw()` (final RMSNorm + the tied-embedding LM head projection). Measured, last-token hidden-state correlation against the fp16 checkpoint's own exact float full-model forward: **0.64 after layer 0** (consistent with Step 6's own single-block number), decaying roughly monotonically to **0.04 by layer 15**; final logit correlation **0.07**; predicted next token `'ad'` vs. the true `' Paris'` (top-5 overlap: 0/5).

This is not a new discoverable bug in any one primitive — every primitive was independently validated in Steps 2–4/6 above against its own exact-float reference with correlations of 0.8–0.999+. It is the compounding of **oracle, per-tensor-ish, pre-calibration quantization noise through roughly 8 quantize/dequantize round-trips per layer × 16 layers** (~128 round-trips total), with no cross-layer error-correction mechanism — the same failure mode that made ViT-Tiny's first naive `forward_int8()` score 0% top-1 before per-channel calibration (`docs/vit_inference_completion_plan.md`), just reached here only after full depth rather than immediately, because each individual block's own composition is correct. The external `int8_w8a8` baseline (§1) reaches 98.7% recovery at this same bit width specifically *because* it uses SmoothQuant + GPTQ, not oracle max-abs scales — real calibration, not a free pass on INT8 itself, is what makes 16-layer depth survivable.

**Status: all of Step 2's primitives are now built and an end-to-end output exists** (the condition set for revisiting deferred fixes — §7's RMSNorm RTL change, this finding). The two candidate next moves are (a) Step 5's calibration pass (likely the highest-leverage fix, given the ViT-Tiny precedent above) and (b) re-examining whether per-layer local-oracle recalibration alone (already done here) is fundamentally insufficient without also constraining the *residual stream*'s own growth across depth — worth a decision before investing further.

### Step 3 — Causal attention masking — ✅ DONE
`causal` flag + `query_pos` param added to `flash_attn_query`/`flash_attn_head` and the `standard_attn_*` cross-check functions (`tools/models/flash_attn.py`), gated so the default (`causal=False`) is provably unchanged (the new code path never executes). Validated two ways: causal output exactly matches a manually-truncated bidirectional call at every position, and flash vs. standard agree within the file's own documented ±2 LSB tolerance.

**Two more findings, same bug class as before, found while validating this against real attention:**
1. **Score calibration collapsed the softmax to near-one-hot** — an arbitrary percentile-range score scale (not yet nats-domain) made position 1's output numerically *identical* to position 0's (traced to a raw score delta of only 14, already enough for `exp(-14)` to vanish to ~1e-6 of the max). Fix: reuse the nats-domain score calibration already validated for ViT-Tiny (`_derive_score_scales`, 1 int8 code = 1 real nat) instead of guessing a range.
2. **Per-tensor Q/K/V scale crushes some heads** — measured directly: one KV head's K used only 37.6% of the global max-abs, another's V only 38.4%. Fixed by using a **per-head** oracle scale (`per_head_scale()`) instead of one scale for the whole projection — exactly the per-tensor-vs-per-channel issue already found and fixed once for ViT-Tiny's Q/K/V, re-appearing at the per-*head* granularity here.

**Third finding, root-caused and fixed, not a new bug:** even after both fixes above, 2 of 4 heads checked (kv heads 2 and 7, used by query heads 8 and 31) still showed correlation 0.36–0.44 vs. 0.84–0.87 for heads 0/1, with head 31's error suspiciously *uniform* across all positions rather than concentrated at BOS. Traced directly: these are strong BOS "attention-sink" heads (measured softmax weight on position 0 of 72.6% and 99.3% respectively at query position 5) — this is §8's BOS/RMSNorm finding, just amplified by heads that weight BOS heavily enough to let its error dominate every output position. §8's fix (`rmsnorm_pipeline`) resolves it: head 8 → 0.97, head 31 → 0.99, no more catastrophic outliers across any of the 32 heads.

### Step 4 — RoPE — ✅ DONE
(Folded into Step 2 above.) Pure CPU math (no new hardware primitive) — done as part of building the Q/K pipeline, not as a separate pass.

### Step 5 — Calibration — ✅ DONE, with a major finding: calibration alone does not fix Step 2's depth-collapse
Ported the per-channel calibration *methodology* (not a copy of the script) from `calibrate_vit_tiny.py`: `tools/scripts/llama32_1b/calibrate_llama.py` runs 12 diverse real-language calibration prompts (not random token ids — the same "random noise is unrepresentative" lesson `calibrate_vit_tiny.py`'s own docstring documents) through the exact float model, and derives FIXED per-layer scales — literal max (100th percentile) for Q/K/V (score-sensitive, per the ViT-Tiny precedent), 99.9th percentile for o-proj/up-proj/down-proj/final-logits, saved to `tools/data/llama32_1b/calib_scales.npz`. `transformer_block_hw_calibrated()` (new, in `llama32_1b.py`) uses these fixed scales instead of Step 2's local-oracle re-derivation — no ground truth needed at inference time, only at calibration time, same split as `calibrate_vit_tiny.py`'s hooks vs. `forward_int8()`.

**Free bonus found while building this**: `gqa_causal_attention_hw()`'s attention-output scale no longer needs ANY oracle or calibration data — ported `calibrate_vit_tiny.py`'s `_derive_attn_scales` insight (`flash_attn_query`'s own normalization already bounds its accumulator to `[-127², 127²]` by construction, independent of the data) directly: a fixed analytic target recovers the real output via V's own scale alone. Verified to match the old oracle-scale version to 4 decimal places (corr 0.99928 vs 0.99931) — one fewer place calibration data is even needed.

**The main finding**: re-running the full 16-layer chain + LM head (same prompt, same methodology as Step 2's chaining test) with these real calibrated scales gives logit correlation **0.19** (up from the oracle run's 0.07) — real calibration measurably helps — but per-layer last-token correlation against the exact float reference still collapses to **noise (≈0, briefly negative) by layer 7–10** and stays there, and the predicted next token is still wrong (`'ion'` vs. true `' Paris'`, 0/5 top-5 overlap). This resolves open decision §9.5 (local-oracle vs. real calibration): **it isn't primarily a calibration-quality problem.** Each individual op is well-calibrated (every primitive validated at 0.8–0.999+ correlation in isolation, Steps 2–4/6); the problem is structural: O-proj's and down-proj's own quantization error gets added directly into the **unquantized float residual stream** every layer with no error-correction term, so it accumulates roughly linearly across depth while the signal itself does not grow fast enough to stay ahead of it. This is exactly the kind of error GPTQ's optimal (Hessian-weighted) weight rounding is designed to suppress at the source — which the external `int8_w8a8` baseline uses and we do not — rather than something a better choice of activation scale can fix.

**Follow-up: SmoothQuant, tried next — confirms the problem is NOT activation-outlier/calibration-shaped either.** `linear_hw()` quantizes its activation input with one PER-TENSOR dynamic scale, which is exactly the setup SmoothQuant (Xiao et al.) targets: migrate a few consistently-large channels' difficulty from activations into weights via a per-channel factor `s` (`x'=x/s, W'=W*s`, an exact identity before quantization — ported `calibrate_vit_tiny.py`'s methodology again, this time the technique itself, not just the percentile convention). Implemented for all four of `linear_hw`'s per-tensor-quantized inputs per layer (`s1`→Q/K/V, `s2`→gate/up, `s_o`→o-proj, `s_down`→down-proj; `s1`/`s2` folded straight into `ln1`/`ln2`'s gamma at zero runtime cost, `s_o`/`s_down` applied as explicit divides since there's no norm to fold into — see `calibrate_llama.py` and `transformer_block_hw_calibrated()`). The calibration data shows real per-channel outlier structure to rebalance (e.g. layer 15's `s_down` spans 0.74–26.2, a >35x range).

Re-ran the same 16-layer chain + LM head test: logit correlation **0.25** (up slightly from 0.19) — a small, real improvement, but the **per-layer collapse pattern is essentially unchanged**: 0.82 → 0.51 → 0.37 → ... → ~0 by layer 7–10, same shape as before SmoothQuant, and the predicted token is still wrong (`' for'` vs. true `' Paris'`, 0/5 top-5 overlap).

**Conclusion from calibration + SmoothQuant alone**: this is not a scale-choice problem — oracle scales (Step 2's local-oracle, already the best possible single-point choice), real percentile calibration, and SmoothQuant's outlier rebalancing all land in roughly the same place. What's left in common across every op in this pipeline is plain round-to-nearest int8 quantization itself, applied at ~8 points per layer × 16 layers ≈ 128 round-trips. This still leaves open WHICH of those ~8 points/layer actually matters — see the ablation below, which answers that and revises the "evenly spread, nothing to target" framing this conclusion implied.

**Follow-up ablation: which nonlinear primitive actually drives it.** Per-primitive error so far was only ever measured in isolation (Steps 2–4/6: RMSNorm 0.8–0.999+, SwiGLU 0.82–0.92) — never which one's *own* approximation error, specifically, dominates once everything is chained 16 layers deep. Tested directly: re-ran the full chain (same SmoothQuant-calibrated pipeline as above) swapping RMSNorm and/or SwiGLU's SiLU step for their exact-float equivalents, one combination at a time, with every linear projection, every calibration/SmoothQuant scale, and the quantization boundary around each swapped op all held exactly as before (`transformer_block_hw_calibrated(..., exact_rmsnorm=, exact_silu=)` — `exact_rmsnorm` uses `rmsnorm_exact()` for every token instead of `rmsnorm_hw_wide()`'s ln/exp Q4.4 approximation; `exact_silu` computes true `silu(gate_hw)*up_hw` instead of `swiglu_hw_bestfit()`'s int8 flat-alpha/wide-ln/saturating-cast approximation, using the SAME already-quantized `gate_hw`/`up_hw` either way, so only the nonlinear composition itself changes):

| Config | layer-15 corr | logit corr | next token |
|---|---|---|---|
| baseline (both hw) | 0.13 | 0.25 | `' for'` |
| exact RMSNorm only | 0.02 | 0.16 | `' in'` |
| **exact SiLU only** | **0.32** | **0.45** | `':'` |
| exact RMSNorm + exact SiLU | 0.37 | 0.48 | `':'` |

**Exact RMSNorm alone does not help (if anything, slightly hurts — within noise, not a real effect given RMSNorm's own isolated error was already 0.999+ for content tokens). Exact SiLU alone very nearly doubles logit correlation, and — unlike every fix tried before — improves correlation at EVERY layer, not just the first one or two** (layer 7: 0.04→0.24, layer 10: 0.00→0.24, layer 13: 0.01→0.11, etc. — a consistent ~0.15–0.25 absolute gain at every depth, not a front-loaded effect that fades). Combining both adds only a little more on top of SiLU alone. **This revises the earlier conclusion: the error is not evenly spread round-to-nearest noise across all ~128 round-trips — it is substantially concentrated in `swiglu_hw_bestfit()`'s own SiLU approximation**, the same primitive whose RTL design (`gentle-painting-lagoon.md`'s earlier SwiGLU plan) deliberately dropped a wider-precision ln unit ("B": `tr_ln_alu` at BITS=8 instead of the shared crossbar's BITS=4) after measuring it unnecessary — but that measurement was accuracy in isolation against synthetic/edge-case vectors, never against 16-layer compounding on real activations, which is exactly the regime this result says matters.

**User-directed pivot: remove our own calibration as a confound entirely.** Everything above still ran on OUR OWN from-scratch calibration/SmoothQuant pipeline — so "exact RMSNorm doesn't help" could have meant "RMSNorm's hw error doesn't matter," or could have meant "our own calibration/SmoothQuant has its own bugs that swamp RMSNorm's much smaller error." No way to tell from inside our own pipeline. Fix: instead of building (and debugging) our own calibration, take the production `int8_w8a8` checkpoint's (§1) own SmoothQuant+GPTQ-calibrated INT8 **Linear** weights and use them completely as-is — no re-derivation, no calibration pass of our own — and ONLY swap in our hardware's RMSNorm/SiLU on top. Confirmed directly from the safetensors (not assumed): plain per-channel int8 weight + per-channel `weight_scale` (bf16) per Linear layer, dynamic per-token activation quantization, `lm_head` and attention explicitly excluded from their own quantization recipe (`config.json`'s `quantization_config`: `targets: ["Linear"]`, `ignore: ["lm_head"]`). New: `load_w8a8_layer_weights()`, `linear_w8a8_hw()` (dequantizes straight to float, no int8 output restaging — matches how a real W8A8 deployment actually works, unlike our own `linear_hw()`), `transformer_block_w8a8_hw()`.

**Step 1, sanity check: does OUR reconstruction of their pipeline reproduce their claimed accuracy?** Ran their int8 Linear weights with EXACT RMSNorm/SiLU (i.e. reproducing what the real deployed W8A8 model itself computes) — logit correlation **0.9935** vs. the fp16 reference, identical predicted token (`' Paris'`). Confirms both the published 98.7% recovery figure independently and that this new harness is built correctly before using it to test anything.

**Step 2, the real test: swap in OUR hardware on top of their now-validated backbone.**

| Config | layer-15 corr | logit corr vs. fp16 | next token |
|---|---|---|---|
| both exact (= their model) | 1.00 | 0.9935 | `' Paris'` (correct) |
| OUR RMSNorm only (SiLU exact) | 0.79 | 0.85 | `' Berlin'` |
| OUR SiLU only (RMSNorm exact) | 0.47 | 0.59 | `' to'` |
| OUR RMSNorm + OUR SiLU | 0.14 | 0.21 | `':'` |

**This is the conclusive result.** With our own calibration no longer a possible confound: **both** of our hardware's nonlinear approximations individually cost real, substantial accuracy (RMSNorm alone: 0.9935→0.85; SiLU alone: 0.9935→0.59 — a bigger single hit than RMSNorm, consistent with the earlier finding, but RMSNorm's cost is now clearly real too, not noise as the earlier confounded test suggested), and together they compound to near-total information loss by layer 15 (0.21) — worse than either alone, and roughly consistent with the two errors interacting rather than simply adding. **The earlier "exact RMSNorm doesn't help" result was an artifact of our own calibration/SmoothQuant noise swamping RMSNorm's smaller error, not evidence RMSNorm's hw approximation is fine.** The headline conclusion of this whole investigation: **neither calibration quality nor GPTQ/SmoothQuant-style linear-op fixes were ever the right lever — the ceiling is set by the precision of our two hardware nonlinear primitives themselves** (`rmsnorm_hw_wide`'s ln/exp Q4.4 approximation and `swiglu_hw_bestfit`'s flat-alpha/wide-ln/saturating-cast approximation), not by anything in the surrounding INT8 linear algebra.

(Softmax/attention's own hardware approximation was deliberately left exact in every row above, to isolate RMSNorm/SiLU cleanly -- it is a separate, not-yet-tested candidate, set aside for now per your direction to focus on RMSNorm/SwiGLU first.)

### Comprehensive SwiGLU/SiLU precision study

User-directed: focus specifically on SwiGLU/SiLU (the larger of the two confirmed contributors above) and find exactly where its hardware approximation is lacking, using `tools/scripts/vpu_precision/tr_vpu_model.py`'s fully-parameterized Python model (bit-exact to the compiled RTL at today's settings -- confirmed below) to sweep every precision knob independently, on REAL LLaMA activations gathered from the validated w8a8-exact backbone (16 layers × 6 prompts, 7.2M elements, 20k randomly subsampled for the sweep) -- not the synthetic/uniform vectors the original "drop fix B" decision was measured on.

**Sanity check (required before trusting any new sweep point): 0/20000 mismatches** between the compiled `swiglu_hw_bestfit()` and the Python model at matching settings (flat alpha, BITS=4, saturate=True).

**Error budget decomposition.** If the hardware's SiLU unit were mathematically perfect (bounded only by the int8 quantization grid — gate at the fixed `SWIGLU_Q44_SCALE=1/16` domain, up at its own dynamic scale), relative error vs. true `silu(gate)*up` would be **~5%** (corr 0.9988). The real hardware (current `swiglu_hw_bestfit`, BITS=4) gets **~33%** (corr 0.96). So the ln/exp/alpha approximation itself — not the quantization grid — is responsible for the large majority of the error; there's real headroom to close.

**Per-fix results, swept independently:**
- **Fix A (flat alpha=1)**: confirmed important and already applied — GELU-tuned alpha gives 45% error; flat alpha gives 33%.
- **Fix C (saturating cast)**: makes **zero measurable difference** on real data (33% either way) — the wraparound case that originally motivated it apparently doesn't occur with real model activations, only with the synthetic uniform test vectors used to justify it. Harmless to keep, but not load-bearing here.
- **Anchor table resolution** (more/wider LUT entries): **zero measurable difference** at either BITS=4 or BITS=8 — rules out the exp/ln backbone's table granularity as a factor.
- **Fix B (wider ln, BITS/`frac_w`)**: real but modest in aggregate — 33%→26% at BITS=8, with a genuine, non-monotonic sweet spot (BITS=10/12/16 are all slightly *worse* than BITS=8, 27.5% vs 26.4%) — the original RTL plan's choice of exactly BITS=8 turns out to be close to optimal, not arbitrary.

**The real finding is in the per-bin breakdown, binned by `|gate|` down to the Q4.4 LSB (1/16):**

| \|gate\| range | gate quantizes to 0 | floor rel-RMSE | current hw (BITS=4) | BITS=8 |
|---|---|---|---|---|
| [0, 0.03125) | 100% | 1.00 (unavoidable) | 1.00 | 1.00 |
| [0.03125, 0.0625) | 0% | 0.38 | **2.16** | **2.16** |
| [0.0625, 0.125) | 0% | 0.20 | **1.13** | **1.13** |
| [0.125, 0.25) | 0% | 0.10 | **0.61** | **0.61** |
| [0.25, 0.5) | 0% | 0.05 | 0.32 | 0.33 |
| [0.5, 1) | 0% | 0.04 | 0.24 | 0.18 |
| [1, 2) | 0% | 0.03 | 0.33 | 0.14 |
| [2, 4) | 0% | 0.02 | 0.50 | 0.12 |

~80% of all real gate values fall below 0.5 in magnitude (this is ordinary: most of a trained model's gate-proj output sits near zero). **In exactly that dominant regime, BITS=8 gives NO improvement at all over BITS=4** (identical numbers) — fix B's entire ~7-point aggregate gain comes from the rarer `|gate|≥0.5` tail, where it roughly halves the error. Meanwhile the hardware's error relative to the already-present quantization floor is **3×–22× worse in the small-`|gate|` bins specifically** — this is not a resolution problem (more mantissa bits doesn't touch it), it is a **structural/formula inaccuracy in `ln_eval`'s fixed-coefficient piecewise approximation** (`yq = (k>>1)+(k>>3)+(k>>4)`, i.e. a fixed linear blend, not a properly-fitted piecewise curve) specifically for inputs just above a power-of-2 breakpoint (`aq=0`) — exactly where every small-`|x|` sigmoid evaluation lands, traced by hand through `ln_eval`/`exp_eval_raw` for a real `|gate|≈0.0625` example (hardware computes `ln(1.9375)≈0.5`, true value `≈0.66` — a ~24% error at that single step, before it even reaches the final multiply).

**Also found, separately: real gate values reach ±23.7**, nearly 3× past the hardware's fixed ±7.9375 (`SWIGLU_Q44_SCALE=1/16`) domain — rare (0.0019% of elements clip) but a real violation of an assumption stated in `swiglu_ffn_hw`'s own comment ("checked first... 100% within ±7.9, max absmax 6.97"), which was based on a much smaller sample (one prompt, Step 6) than this 16-layer/6-prompt gather. Not the dominant error source (too rare to move the aggregate), but worth fixing on its own merits — those specific elements get a ~3x-wrong individual value.

**Recommendation**: "widen BITS to 8" (the original fix B, as conceived) is NOT the highest-leverage fix — it only helps the minority tail. The highest-leverage fix is improving `ln_eval`'s approximation specifically in the region immediately after a power-of-2 breakpoint, since that's where the bulk of real activity actually lives — e.g. an extra anchor/breakpoint there, or properly-fit per-segment coefficients instead of the current fixed `0.5+0.125+0.0625` blend, rather than (or in addition to) simply widening the mantissa. This is a new, more targeted direction than any of A/B/C in the original SwiGLU plan, not yet designed or scoped.

### Two software fixes implemented and validated (user-directed: fix1 adopted, fix2/fix3 dropped)

Hand-tracing `tr_ln_alu.sv`'s actual RTL (not just the Python model) found the small-`|gate|` error has **two distinct, separable causes**:

1. **`ln_eval`'s ×0.6875(≈ln2) multiply is realized as three independently-FLOORED shifts** (`(k>>1)+(k>>3)+(k>>4)`) instead of one combined multiply-then-round — this throws away precision unnecessarily (hand-traced example: true `ln(1.9375)=0.661`; the exact 0.6875×k arithmetic gives `0.645` — close; the actual three-floor realization gives only `0.5` — most of the gap is from this implementation choice, not the fundamental approximation). **Fix1**: `(k*11 + 8) >> 4` (one multiply, one rounded shift). Three candidate fixes were implemented and compared (fix1: precise multiply, same linear form; fix2: 2-segment piecewise fit; fix3: 8-segment) — isolated `ln()` accuracy improved similarly for all three (median relative error 24%→~4-5.5%), and fix1 (the cheapest) tied for best or won outright in the full SwiGLU pipeline test, so **fix2/fix3 were dropped — fix1 only, going forward.**
2. **A second, separate mechanism, found by testing fix1 against the per-bin data**: fix1 alone improved the isolated `ln()` computation a lot but barely moved the dominant `|gate|<0.5` bins' SwiGLU-level error at all. Traced to `swiglu_hw_bestfit`'s own two-pass structure: `silu(x)` is quantized down to int8 in `scratch_a` *between* the SiLU pass and the gate-multiply pass, **before** multiplying by `up` — for small `x`, `product=x*sigma` is already smaller than `2^frac_w`, so the shift-down to int8 collapses it to 0 or 1 regardless of how precisely `sigma` was computed upstream. **Output-precision fix**: don't quantize `silu(x)` early — carry the wide, un-shifted product through to the gate-multiply, and requantize to int8 only **once**, after the real `silu(x)×up` product (the "widen `scratch_a`, don't fuse the two opcodes" option from the earlier hardware-impact discussion).

**Combined (fix1 + output-precision fix), tested on the same real-activation bins**:

| \|gate\| | floor | baseline | fix1 only | output-fix only | **fix1+output-fix** |
|---|---|---|---|---|---|
| [0.03, 0.06) | 0.38 | 2.16 | 2.16 | 1.03 | **0.98** |
| [0.06, 0.13) | 0.20 | 1.13 | 1.13 | 0.64 | **0.61** |
| [0.13, 0.25) | 0.10 | 0.61 | 0.61 | 0.34 | **0.31** |
| [0.25, 0.5) | 0.05 | 0.32 | 0.33 | 0.25 | **0.19** |
| [0.5, 1) | 0.04 | 0.24 | 0.18 | 0.28 | **0.14** |
| [1, 2) | 0.03 | 0.33 | **0.21** | 0.37 | 0.22 |
| [2, 4) | 0.02 | 0.50 | **0.27** | 0.51 | 0.30 |

Aggregate rel-RMSE: 33.4% (baseline) → 19.4% (combined) — the combination wins or ties in nearly every bin, including the dominant small-`|gate|` ones where neither fix alone did much (output-fix alone is mildly worse than baseline for `|gate|≥1` on its own — some rounding-bias interaction not yet chased down — but combined with fix1 it's fine everywhere).

**End-to-end validation (the step this whole investigation has insisted on at every stage: isolated-primitive accuracy must be confirmed at real 16-layer depth, not trusted on its own)** — plugged the combined fix into `transformer_block_w8a8_hw`'s SiLU slot (new `swiglu_fn` parameter, defaults to unchanged behavior) and re-ran the clean W8A8-backbone chain:

| Config | logit corr vs. fp16 |
|---|---|
| their model (both exact) | 0.9935 |
| RMSNorm exact + OUR SiLU (unfixed) | 0.59 |
| RMSNorm exact + OUR SiLU (fix1+output-fix) | **0.85** |
| OUR RMSNorm + OUR SiLU (unfixed) | 0.21 |
| OUR RMSNorm + OUR SiLU (fix1+output-fix) | **0.55** |

With RMSNorm held exact, the software fix recovers the large majority of SiLU's own cost (0.59→0.85, out of a max of 0.9935) — a far bigger practical win than the isolated 33%→19% RMSE number alone would have suggested, confirming (again) that modest-looking per-call error reductions compound into large accuracy recovery over depth. With both nonlinear primitives on our hardware, 0.21→0.55 — real, but now bottlenecked by RMSNorm's own remaining error (0.55 vs 0.85), which is under its own equivalent investigation next.

**Open decision, not resolved here**: (a) accept the current hardware-precision ceiling and move to FPGA-adjacent work (§4, §9) — the finding itself (not just the number) is a real thesis result either way; (b) scope a targeted fix to `ln_eval`'s small-input accuracy specifically (the new direction above), which the data says matters far more than BITS width; (c) revisit RMSNorm's own ln/exp precision with this same real-data, per-bin methodology (not yet done — RMSNorm was only tested as a whole, not decomposed the way SwiGLU just was); (d) test softmax/attention's own hardware approximation the same way (set aside earlier at your direction, still untested). GPTQ remains conclusively ruled out as the lever.

### Step 6 — Tokenizer / embedding / LM head (software PoC)
Tokenization and detokenization run on the host (cheap, no need for acceleration) using the HF tokenizer already bundled with both downloaded checkpoints. Embedding lookup is a row-gather, not a matmul — trivial in software. The LM head (hidden→vocab, 2048×128256) is the one expensive new matmul this model has that ViT-Tiny didn't — tiles the same way other projections do via `tr_matmul`, just much larger (see §4 for why this is the memory-side risk, separate from the compute-side tiling which works unchanged).

### Step 7 — KV cache
Implement `roadmap.md` §8.9's sketch concretely for this model: DDR region per layer, `[seq_len][n_kv_heads][head_dim]` for K and V, appended per decode step. Small relative to weight traffic (see §4) — not the bottleneck here.

### Step 8 — Accuracy validation against both baselines
Correlate the hardware-faithful INT8 golden model against the fp16 reference (per-layer, same block-by-block correlation methodology used throughout the ViT-Tiny debugging), and compare end-task accuracy/perplexity against the published `int8_w8a8` numbers from §1 as the external target band.

### Step 9 — FPGA bring-up
Only after Steps 1–8 pass in software. Reuses the proven Quartus/Cyclone IV E flow ([fpga_synthesis.md](fpga_synthesis.md)) unchanged for synthesis/programming — the new work here is resolving §4 (weight streaming at this scale) and wiring the SwiGLU opcode's control-path integration (§3) into the same `xbox_xlr_trsoc` dispatch ViT-Tiny already uses on real hardware.

---

## 7. RTL change needed: RMSNorm doesn't generalize past N=8

Found while building Step 2 (`tools/models/llama32_1b.py`'s `rmsnorm_hw_wide`).
Not yet implemented in RTL — this section is the design note to implement
from later; the current workaround is a pure-Python stand-in.

### The problem

`tr_soc_ctrl_int.sv`'s RM_P1..P4 (opcode `0x03`) is hardwired for **N=8**:
`CONST_LN_SQRT_N = 8'd17` (`= round(0.5·ln(8)·16)`) is a fixed `localparam`,
and `tr_nonlinear_vpu.sv`'s `rms_s_shifted = vpu_dot_out >>> FRAC_W` has no
N-dependent scaling. LLaMA's RMSNorm reduces over `hidden_size=2048`, not 8.
Chunking 2048 elements into 256 independent groups of 8 and calling the
existing opcode per group gives 256 locally-correct-looking but **globally
wrong** normalizations (each group normalizes by its own 8-element RMS, not
the true 2048-wide RMS).

### First fix attempt — failed, and the reason is the real finding

The obvious generalization: keep computing `ln(S)` where `S` is the full
2048-wide sum of squares, and just correct the extra width analytically by
adding `+0.5·ln(2048)` instead of `+0.5·ln(8)` afterward (i.e. reuse the
*existing* design's own "ln(SUM), then correct" structure with the right
constant). **This fails badly** — measured RMSE 70–110% of the signal
against the exact float RMSNorm, on real embedding vectors from the fp16
checkpoint.

Root cause, confirmed by direct trace (not guessed): `ln_eval`'s own output
is Q4.4, range ±127 codes = ±7.94 real. `ln(S)` for a 2048-wide sum is
naturally ~11–15 in magnitude for realistic activations — it **saturates
`ln_eval`'s output clamp before the `+0.5·ln(N)` correction ever gets
applied**, independent of `W_MAC` width (verified directly: `W_MAC`=16 vs.
24 gave byte-identical, equally-wrong results — ruled out the width of the
sum-of-squares accumulator as the bottleneck; the real bottleneck is
downstream, at `ln()`'s own output representation).

### The actual fix

Divide by N **before** calling `ln()`, not after: compute `ln(mean of
squares)` instead of `ln(sum of squares)`, via an extra `log2(N)`-bit right
shift applied to `S` ahead of the ln call. This keeps `ln()`'s input in the
same bounded range the N=8 design already works in, for any power-of-2 N —
and it **removes the need for the additive `+0.5·ln(N)` correction
entirely** (cleaner than the existing N=8 design, which only works today
because N=8's `S` happens to stay small enough that the correction never
has to rescue an already-saturated `ln()` call).

Measured after this fix (same real embedding vectors, same fp16 reference):
RMSE 3.6–15.6% of signal, correlation 0.999+, for 5 of 6 test tokens. One
token (`<|begin_of_text|>`) still shows corr 0.86 / RMSE ~51% — traced to
the pre-existing sign-guarded "growth" branch (`mean(x²)<1`, needing the
reciprocal-of-exp approximation), a known, already-coarser-precision path
at N=8 too (see `rmsnorm_hw_model_signguard_fixed`'s own comments in
`tr_math_model.hpp`) — not introduced by this fix, and not yet investigated
further.

### Proposed RTL change

1. Add a new controller-settable register for `LOG2_N` (the extra
   right-shift amount), analogous to how `REQ_MULT`/`REQ_SHIFT` are already
   runtime-configurable rather than hardcoded — e.g. a new MMIO address in
   `tr_soc_ctrl_int.sv`, defaulting to `0` (today's N=8 behavior, zero
   change for every existing caller).
2. Apply it in `tr_nonlinear_vpu.sv`'s `rms_s_shifted` computation:
   `vpu_dot_out >>> (FRAC_W + LOG2_N)` instead of the current fixed
   `>>> FRAC_W`.
3. `CONST_LN_SQRT_N` becomes unnecessary once `LOG2_N` is set correctly for
   the call (the correction and the pre-shift do the same job; doing it via
   the pre-shift is what actually works past N=8) — either gate it to 0
   when `LOG2_N≠0`, or remove it and always pre-shift (even N=8 can use
   `LOG2_N=3` instead of the `+17` correction — worth checking this
   reproduces today's exact N=8 behavior bit-for-bit before relying on it
   for ViT-Tiny-style callers too, not assumed here).
4. Verification: same convention as every other RTL change this session —
   exhaustive/directed testbench against the Python model above
   (`rmsnorm_hw_wide` in `tools/models/llama32_1b.py`) as the golden
   reference, plus a regression check that `LOG2_N=0` reproduces today's
   `rmsnorm_hw()`/RM_P1..P4 behavior bit-exactly.

Not done in this pass — the software PoC (§5) uses the pure-Python
`rmsnorm_hw_wide()` as a stand-in in the meantime, explicitly not a
golden-model/RTL-verified function the way `swiglu_hw_bestfit()` is.

---

## 8. Known problem: BOS (and other outlier-heavy tokens) hit RMSNorm's coarse growth branch — ✅ FIXED

Found while validating Step 3 (Q/K/V projections); investigated and fixed
immediately rather than deferred, after confirming during Step 5's
attention debugging that it was worse than "one token's worth of noise"
(see the attention-sink evidence below, added after the initial write-up).

**Evidence.** `<|begin_of_text|>` (BOS, token id 128000) has embedding
kurtosis **198.8** vs. ~3 (Gaussian baseline) for ordinary content tokens —
a few dominant outlier channels, everything else tiny (the same
"massive-activation"/outlier-channel pattern already seen in the ViT-Tiny
work, and documented in the LLM.int8() quantization literature — not a
one-off quirk of this checkpoint). A per-token max-abs quantization scale
is set by the outlier, crushing the rest of the vector down to a small
`rms_code`, which lands RMSNorm's sign-guard logic in the coarser "growth"
branch (the `round(256/E)` reciprocal-of-exp approximation, intrinsically
less precise for small `E`) instead of the main decay-side exp() path.
Measured: BOS's RMSNorm correlation 0.86 vs. 0.999+ for every content
token tested (§7's validation); this measurably propagates into Step 3's
Q/K/V projections (correlation 0.61–0.94 for BOS vs. 0.998+ for content
tokens).

**Why it mattered, confirmed (not just "one token out of 2048 attention
positions"):** BOS is the same fixed vector on *every* prompt — a
deterministic, repeatable degradation, not noise that averages out. Traced
directly with real data (layer 0, 6-token prompt): some attention heads are
strong BOS "attention-sink" heads — measured softmax weight on position 0
of **72.6%** (head 8) and **99.3%** (head 31) at query position 5. Because
`V[BOS]`'s own hardware-vs-exact correlation was only 0.42 (vs. 0.99+ for
content-token V), these heads' entire output was dominated by that one bad
value *regardless of query position* — exactly the uniform-across-positions
symptom first noticed in Step 5, now explained: it wasn't a new bug, it was
this one amplified by attention-sink heads.

**Fix, implemented:** `rmsnorm_pipeline(x, weight, token_id)` in
`tools/models/llama32_1b.py` dispatches to `rmsnorm_exact()` (true float
RMSNorm) for `EXACT_TOKEN_IDS` (currently `{128000}`, BOS) and
`rmsnorm_hw_wide()` otherwise — BOS's embedding never depends on context,
so precomputing it in exact float costs nothing and needs no RTL change.
Measured result on the same layer-0 attention test: head 8 correlation
0.36 → **0.97**, head 31 0.44 → **0.99**; across all 32 heads, the
catastrophic outliers (0.3–0.4) are gone, leaving only ordinary
accumulated int8 quantization noise (0.7–0.99) for the rest. Use
`rmsnorm_pipeline()` (not `rmsnorm_hw_wide()` directly) in every step from
here on.

Not yet checked: whether the model's *other* special tokens (`<|eot_id|>`,
`<|finetune_right_pad_id|>`, etc.) have the same outlier structure and need
adding to `EXACT_TOKEN_IDS` — only BOS confirmed and fixed so far.

### Follow-up, §5's RMSNorm-vs-SiLU split: comprehensive RMSNorm study, same methodology as SwiGLU's

User-directed: once the SwiGLU study (above, and its new subsection in §5)
found a concrete fix, run the same diagnosis on RMSNorm. Gathered real
per-token residual-stream vectors (both `ln1`'s input and `ln2`'s input,
880 token-vectors pooled across 16 layers × 6 prompts) from the validated
w8a8-exact backbone, and decomposed the error budget the same way.

**Major surprise: the "growth branch" is not rare — it's the norm.**
§8's BOS finding above treated `mean(x²)<1` as a special, outlier-driven
case (BOS's extreme kurtosis). Across real residual streams at every
layer, **92% of all token-vectors land in the growth branch** — ordinary,
unremarkable tokens, not just BOS. The earlier framing ("rare outlier
case") only looked true because it was only ever checked at the embedding
layer; deeper in the network, small per-element residual magnitude turns
out to be the typical case, not the exception.

**Error budget**: quantization floor 2.1% rel-RMSE (excellent — same
pattern as SwiGLU, the grid isn't the bottleneck). Current hardware:
25.3% (12× the floor). `ln_eval` fix1 (the same shared primitive SwiGLU
uses): 19.5% — a real but partial 23% reduction, smaller than its SwiGLU
impact.

**Binned by branch:**

| branch | n | floor | current | fix1 |
|---|---|---|---|---|
| decay (`mean(x²)≥1`) | 73 (18%) | 0.012 | 0.084 | **0.057** (32% better) |
| growth (`mean(x²)<1`) | 327 (**82%**) | 0.021 | 0.280 | 0.261 (7% better) |

Same shape as SwiGLU (fix1 helps the minority branch more than the
dominant one), but messier under the surface: binned by `mean(x²)`
magnitude, fix1 gives **zero** improvement in two specific ranges
(`[0.1,1)`: 43% error, completely flat; `[100,1e6)`: 64% error, completely
flat) while helping substantially elsewhere (`[0,0.001)`: 39% reduction).

**Why fix1 stalls in those specific ranges**: the growth branch doesn't
only call `ln_eval` — it also computes a **reciprocal**,
`inv_rms = round(2^(2·frac_w) / E)`, which fix1 never touches. Reciprocals
amplify whatever quantization error is already in `E` nonlinearly (worse
as `E` shrinks), which would explain a sharp on/off pattern rather than a
gradual one. Not yet hand-traced or tested — the natural next step,
mirroring exactly how the SwiGLU output-precision fix was found (test the
specific suspect mechanism directly against real data before proposing an
RTL change).

**Status**: RMSNorm's dominant error source is NOT confirmed yet the way
SwiGLU's was — this narrows it to "likely the growth-branch reciprocal,"
not "found and fixed." Not yet decided whether to pursue this.

### Three follow-up hypotheses tested against real data — all three falsified

Dug further into the reciprocal computation (`inv_rms = round(2^(2·frac_w)/E)`
in the growth branch). Hand-tracing individual real samples kept turning up
what looked like a clean, exact bug — but **every one of the three
candidate fixes this suggested, when validated against the full real
dataset (not just the hand-traced examples), made the aggregate error the
same or worse**, not better. Recorded here so this dead-end isn't
re-walked:

1. **Floor-collapse in `mean_shifted`** (confirmed real and fixed): `S >> (frac_w+log2n)` is a bare floor with no rounding, so any token with code-domain RMS below ~4.0 floors to exactly `mean_shifted=0`, and `ln_eval(0,...)` short-circuits to a hardcoded 0 — every such token gets numerically *identical* treatment regardless of its actual value. **Fix (kept, validated)**: add a rounding term to the shift. Real, modest, safe: 26.9%→23.7% overall, concentrated in the growth branch (24.0%→18.1%). This is the one genuine, validated win from this whole sub-investigation.

2. **Additive log-constant correction** (tested, falsified): hand-derived a missing `+2·frac_w·ln2` term that should, symbolically, correct a scale mismatch between the mean-based pre-shift (§7's fix) and `ln_eval`'s own internal `/2^bits` convention. Verified by hand on 3 synthetic RMS values (4, 8, 16) — each came out numerically exact. Applied broadly: aggregate error exploded to 95.7%, even after also widening the anchor table (to rule out range-saturation as the cause). The "fix" was correct for those 3 specific values and wrong in general.

3. **Representation-width widening** (tested, falsified): hypothesized `inv_rms`'s 4 fractional bits are simply too narrow for the dynamic range real RMS spans (observed 0.0003 to 300+ in `mean(x²)`). Swept `frac_w` from 4 to 20, scaling the anchor table's real-valued coverage proportionally at each width (to avoid hypothesis #2's range-saturation confound). Result: monotonically *worse* with width — 23.7% (frac_w=4) → 96.2% (frac_w=8) → 100% (frac_w=20). Decisively rules out "just needs more bits" as the lever (unlike SwiGLU, where this exact style of test — properly controlling for anchor-table range — was the one that worked).

4. **Final-shift rescale** (tested, falsified as a UNIVERSAL fix — but the follow-up below narrows why): hand-traced two real samples and found `inv_rms` off from its target by a suspiciously exact factor of `2^frac_w` in both (16× and 64×, matching `2^4` and `2^6` precisely) — while correlation stayed ~1.0, meaning only the *scale*, not the *shape*, looked wrong. Proposed fix: carry `inv_rms` wide (no early truncation) and apply the `2^frac_w` correction once, at the final shift, instead of truncating early (the mistake in #2). Tested across the full dataset at every correction amount from `2^0` to `2^6`: monotonically *worse* at every single step (23.7%→72.9%→...→98.6%).

**Follow-up (user-prompted — "did you expand the LUT AND widen the whole datapath?"): the `2^frac_w` bug is real, but only for one unusual outlier sample, not the dataset.** Segmenting by branch *and* by whether `mean_shifted` hit the degenerate `==0` floor-collapse (bug #1) resolved the contradiction: for the *normal* (non-degenerate) case, baseline performance is actually fine in decay (6.3% rel-RMSE, n=317, near the 2% floor) and real-but-moderate in growth (27.2%, n=1443) — **with no correction**. Applying the `2^frac_w` "fix" to these same normal-case segments makes both catastrophically worse (93%+). The sample that originally suggested this bug (`mean(x²)=0.0003`) was an extreme, unrepresentative outlier — hand-tracing 1-3 examples before segmenting the full dataset by regime is exactly how both this and hypothesis #2 went wrong.

**Corrected, narrower conclusion**: the one validated fix (rounding, #1 above) is real and should be kept. Beyond it, the normal-case decay branch doesn't need further work (already near the floor). The remaining open target is specifically **growth branch's 27% error in its own normal (non-degenerate) case** — smaller than earlier aggregate numbers suggested (those conflated this with the much worse degenerate-collapse cases rounding already fixes), and not yet explained by anything tested so far (not the additive constant, not width, not the final-shift rescale — all tested specifically against this now-isolated segment would be the natural next step, not yet done). Given the effort-to-result ratio so far, this is a reasonable point to pause and let the user decide whether to continue with this more precisely-targeted follow-up or treat it as a documented open problem.

> **CORRECTION (2026-10-13) — supersedes the RMSNorm attribution in this section and in "Stage ablation" above.**
> The RMSNorm operator-level numbers (23.7% -> 4.4%, floor 2.1%, "82% of tokens clip", "the int8 output clip dominates")
> were measured with **layer 0's RMSNorm gamma applied to every layer's vectors**. Real gammas in deeper layers suppress
> the massive-activation channels, so those channels matter far less than that evaluation assumed. Re-measured with each
> layer's own gamma (`tools/scripts/llama32_1b/ablate.py`, `stage_ablation.py rmsnorm`): shipped RMSNorm 14.7% (not
> 23.7-26.9%), quantization floor 3.7%, the int8 output clip is worth ~1.8 points (not ~14), and the **dynamic output shift
> gives no benefit** (operator level 5.99% with vs 5.65% without; end-to-end mean corr over 4 prompts 0.9839 vs 0.9847).
> The end-to-end gains reported here (RMSNorm alone 0.847 -> 0.988) are real (they used real gammas) but come from a
> bundle of individually redundant changes — removing any single one costs <= 0.003 corr — with rounding the most important
> (14.7% -> 7.7% on its own). SwiGLU and attention results are unaffected (they used their real inputs).
> Current, corrected summary: `docs/llama_hw_summary.md`.

### Stage ablation (Step 1 of the follow-up plan) — the dominant RMSNorm error is the int8 OUTPUT CLIP, not any pipeline stage

Swapped each stage (mean, ln, half, exp, recip, final) for exact float, one at a time and cumulatively, on the growth/non-degenerate segment (n=1443). Even **all six stages exact left 23.9% error** (baseline 27.4%; ln/exp-only swaps each move it ~1-3pp) — so the error is not in the pipeline stages. Cause: the output `y_code` is Q4.4 int8, i.e. clipped to **|x/rms| <= 8**, but real normalized residuals have massive-activation channels: median per-token max |x/rms| = 12.9 (p90 23.4, max 28.9), and **82% of tokens have at least one element beyond ±8**.

| | median rel-RMSE |
|---|---|
| all-exact pipeline, output clipped ±8 | 19.2% |
| all-exact pipeline, NO clip | **2.07%** (= the quantization floor) |
| hw baseline, output clipped ±8 | 23.7% |
| hw baseline, NO clip | 10.2% |

So the clip accounts for roughly 14pp of the ~24pp; the remaining ~8pp (10.2% vs 2.07%) is genuine stage error (ln/exp approximation).

**This also resolves the earlier "exact 2^frac_w scale bug" mystery**: `y_code` is a Q4.4 value (real = y_code/16), so `inv_rms = 2^(2·frac_w)/rms` is the *correct* quantity — `(x_code·inv)>>frac_w = 16·x/rms`. There was never a scale bug; the "fix" attempts were fighting the output convention, which is why they all made things worse.

**Proposed fix (not yet tested)**: because `max|x_code| = 127` by construction (per-token dynamic input quantization), the output maximum is known from `inv_rms` alone — pick the output right-shift as `bit_length(inv_rms)` instead of fixed `frac_w`, emit y at a per-token power-of-two scale, and pass that scale to the following matmul as its `x_scale` (which already quantizes its input dynamically per token). Cost: one leading-zero count on `inv_rms` plus a variable shifter; no extra max-reduction.

> **CORRECTION (2026-10-13) — supersedes the RMSNorm attribution in this section and in "Stage ablation" above.**
> The RMSNorm operator-level numbers (23.7% -> 4.4%, floor 2.1%, "82% of tokens clip", "the int8 output clip dominates")
> were measured with **layer 0's RMSNorm gamma applied to every layer's vectors**. Real gammas in deeper layers suppress
> the massive-activation channels, so those channels matter far less than that evaluation assumed. Re-measured with each
> layer's own gamma (`tools/scripts/llama32_1b/ablate.py`, `stage_ablation.py rmsnorm`): shipped RMSNorm 14.7% (not
> 23.7-26.9%), quantization floor 3.7%, the int8 output clip is worth ~1.8 points (not ~14), and the **dynamic output shift
> gives no benefit** (operator level 5.99% with vs 5.65% without; end-to-end mean corr over 4 prompts 0.9839 vs 0.9847).
> The end-to-end gains reported here (RMSNorm alone 0.847 -> 0.988) are real (they used real gammas) but come from a
> bundle of individually redundant changes — removing any single one costs <= 0.003 corr — with rounding the most important
> (14.7% -> 7.7% on its own). SwiGLU and attention results are unaffected (they used their real inputs).
> Current, corrected summary: `docs/llama_hw_summary.md`.

### RMSNorm fixed in software (`rmsnorm_hw_wide_v2`) — supersedes the "open problem / pause" conclusion above

Built up one validated change at a time (real residual-stream data, 1760 token-vectors, median rel-RMSE vs exact; floor 2.1%):

| step | rel-RMSE (all) | growth | decay |
|---|---|---|---|
| baseline `rmsnorm_hw_wide` (+rounded mean shift) | 23.7% | 19.0% | 63.2% |
| + dynamic output shift (`bit_length(inv_rms)`, per-token pow-2 output scale) | 10.5% | 11.2% | 8.2% |
| + `inv_rms` carried wide (`exp_eval_raw`, +8 frac bits) | 7.9% | 8.3% | 3.2% |
| + `ln_eval` fix1 | 6.1% | 6.5% | 3.2% |
| + 3 extra fractional bits of the mean into `ln`, rounded halving | **4.4%** | 4.8% | 3.2% |

Order matters: widening `inv_rms` (and the earlier "width" experiments) did nothing while the fixed Q4.4 output clip (±8) was masking everything; once the dynamic shift removed that clip, each stage's precision became visible. Extra mean bits gain flattens beyond k=3.

**End-to-end, 16-layer W8A8 backbone, logit corr vs fp16 (their model: 0.9935):**

| config | corr | token |
|---|---|---|
| old RMSNorm + exact SiLU | 0.847 | `Berlin` |
| **RMSNorm v2 + exact SiLU** | **0.988** | `Paris` |
| old RMSNorm + fixed SiLU (fix1+output-precision) | 0.548 | `well` |
| **RMSNorm v2 + fixed SiLU** | **0.753** | **`Paris`** |

RMSNorm alone is now essentially closed (0.847 -> 0.988 of a 0.9935 ceiling). With both of our nonlinear primitives running (the original 0.21 collapse), we are at 0.753 and the correct top-1 token for the first time. The remaining gap (0.988 -> 0.753) is SiLU's residual error.

**Hardware impact (tr_nonlinear_vpu RMSNorm path, not yet implemented in RTL):** (1) output shifter: variable right shift by `bit_length(inv_rms)` replaces the fixed `>>frac_w`, plus emitting that shift to the consumer as the matmul `x_scale` (the matmul already quantizes per token); (2) `inv_rms` datapath widened by `anchor_q_bits` (exp raw product kept, reciprocal numerator widened); (3) `tr_ln_alu` input +3 bits and fix1's rounded multiply; (4) rounded mean shift and rounded halving. All combinational; no new pipeline stage. Needs the same mode-bit gating as the SwiGLU changes so GELU/Softmax stay bit-exact. Also still unchecked against the real RTL's `W_MAC=16` sum cast.

### SiLU study, round 2 (after RMSNorm v2): `swiglu_hw_v2`

Same method that worked for RMSNorm: stage-by-stage ablation of the current best SwiGLU (flat alpha, fix1, wide product, single requant) on the cached real gate/up data, one stage swapped for exact float at a time.

| swap for exact | rel-RMSE (all) |
|---|---|
| baseline | 19.4% |
| final int8 output rounding/clip | 14.6% (fixes the small-\|gate\| bins: 0.98 -> 0.50) |
| whole sigmoid chain (exp, ln, exp) | 13.7% (fixes the \|gate\| >= 0.5 bins) |
| both | **4.86% = the quantization floor** |

Two roughly equal contributors, as with RMSNorm: **output format** and **chain precision**.

1. **Output format.** `y_i8 = silu(x)*up` was rounded to integer multiples of `up_scale`, but `silu(gate)*up` is much smaller than `up` when gate is small, so the small-gate bins collapsed. Fix: per-token dynamic output gain `2^e` (real = y_i8 * up_scale / 2^e), chosen so max|y| just fits int8 — the RMSNorm v2 idea again. Worth ~2.6 points of end-to-end correlation (0.9455 -> 0.9716 with the static gate scale, no-gain vs gain).
2. **Chain precision — and the earlier "drop fix2/fix3" call reversed.** Widening the chain's internal `frac_w` alone plateaus (fw=6: 11.8%) because `ln_eval`'s curve error then dominates: with an *exact* `ln` at fw=8 the whole pipeline reaches 5.2% (= floor). The earlier test showed 2-/8-segment `ln` fits buying nothing, but that was in the masked regime (output rounding + narrow chain hid everything). Re-tested in the wide chain: fix1 11.8% -> **2-segment 5.7%** (fw=6), 8-segment 5.5%. So **frac_w=6 + 2-segment `ln`** it is; 2 segments is enough.
3. **A 256-entry table is bit-identical to per-element evaluation** (the chain depends only on the int8 gate code), which made the end-to-end runs fast; the hardware still evaluates per lane.

**New finding that the element-wise bins and 20k random sample could not see: gate outliers carry the energy.** 140 elements (0.0019% of 7.2M) with |gate| > 7.94 carry **87% of the reference SwiGLU output energy and 100% of the quantization-floor error** (the Q4.4 gate input clips at +-7.94; real values reach 23.7). They sit in layers 0, 1, 13, 14, 15 (the massive-activation layers; max gate in every other layer is <= 6.4) and 89 of 880 token-layer rows. A static per-layer power-of-two gate scale (`gate_shift` 1-2 in those layers, applied as a code shift in the alpha stage; set by firmware per layer like the requantizer mult/shift) would cover them with no runtime max-reduction.

**End-to-end (16-layer W8A8, RMSNorm v2 on, "The capital of France is", fp16 ceiling 0.9881 with exact SiLU):**

| SwiGLU | corr vs fp16 | token |
|---|---|---|
| previous best (fix1 + output precision) | 0.753 | Paris |
| `swiglu_hw_v2`, gate_shift = 0 everywhere | **0.977** | Paris |
| `swiglu_hw_v2` + static per-layer gate_shift | 0.972 | Paris |
| `swiglu_hw_v2`, no dynamic output gain | 0.946 | Paris |

**Held-out check of `swiglu_hw_v2`** (3 prompts not used in any calibration/fit; RMSNorm v2 on; logit corr vs fp16, exact-SiLU ceiling in brackets): largest planet 0.985 [0.991], Einstein 0.967 [0.975], gold 0.981 [0.979]; the correct token every time. **It generalizes.** The static per-layer gate scale (`gate_shift` 1-2 in layers 0,1,11,13,14,15) lowered correlation on all four prompts tested (0.972/0.979/0.958/0.972 vs 0.977/0.985/0.967/0.981) and moved logit error up or down depending on the prompt, so **default `gate_shift = 0`; the massive-activation gate clipping (87% of output energy in 0.002% of elements) turned out not to matter end to end** — the energy is dominated by outlier channels whose exact magnitude evidently matters less downstream than the resolution given up elsewhere. Kept as an optional per-layer knob, not enabled.

## 10. Attention with the VPU softmax (CPU-orchestrated flash attention)

**Scope**: validate the VPU softmax primitive (`softmax_hw`: fixed N=8, Q4.4 int8 in, Q0.8 uint8 out, ln/exp backbone, SM_P1..SM_P4) as the attention softmax, with the CPU orchestrating a flash-style tiled softmax over an arbitrary number of keys. Code: `tools/models/vpu_softmax_attn.py` (`softmax_hw_ex_vec`, `attention_vpu`, `attention_exact_fast`).

**Division of labour modelled.** Hardware, per 8-key tile (bit-exact): max, sum exp, ln(S), probabilities (Q0.8) and `z = max + ln(S)` (int8, Q4.4; the existing `softmax_hw_model_ex` extension). CPU/controller: int32 QK^T accumulate, subtract the row max in the accumulator domain, requantize to a Q4.4 code (`(acc-max)*mult>>20` with a per-head multiplier; clip to [-128, 0]), skip tiles whose valid keys are all clipped at -128, cross-tile logsumexp of the tile `z` values (float, controller side), tile rescale `exp(z_t - Z)`, `P.V` accumulate.

**Vectorized port.** `softmax_hw_ex_vec` (numpy tables for the exp backbone raw product and the 16-bit-slice ln) is **bit-exact** against the compiled `softmax_hw_batch` (probabilities) and `softmax_hw_ex` (z): 0 mismatches over 72,000 probabilities and 9,000 `z` values (full-range and realistic score tiles). `attention_exact_fast` equals the slow exact attention to 2e-15.

**Ablation on real captured Q/K/V** (clean W8A8 backbone, 8 prompts x 16 layers, incl. two ~75-token prompts; mean relative RMSE of the attention output vs exact float):

| stage | short | long |
|---|---|---|
| int8 Q/K/V (per-head, dynamic) | 5.0% | 5.4% |
| + Q4.4 score quantization | 5.1% | 5.5% |
| + VPU tiles (shipped `ln`), skip clipped tiles | **13.2%** | **11.1%** |
| + renormalize the combined probabilities | 5.5% | 5.7% |

Score quantization to Q4.4 (1/16-nat steps, range 8 nats below the row max) is essentially free — much finer than the old firmware path's 1 nat/code. The VPU tile adds ~8 points, but it is almost entirely a **mass bias, not a shape error**: the within-tile distribution is accurate (TVD 0.7%), while tile mass averages **1.116** (z biased -0.12 nats). Cause: SM_P3's `ln(S)` uses the same floored-triple-shift `ln_eval` found in SwiGLU/RMSNorm (`z` error: mean -0.1225, std 0.062 nats).

**Fix = the same shared `ln` fixes** (applied to SM_P3's table), no division needed:

| SM_P3 ln | tile mass (mean/std) | attention error short / long |
|---|---|---|
| shipped | 1.116 / 0.067 | 13.2% / 11.1% |
| fix1 (rounded multiply) | 1.052 / 0.037 | 7.9% / 7.3% |
| **2-segment (pw2)** | ~0.99 / 0.023 | **6.2% / 6.1%** |
| exact ln at 1/16 resolution | 0.991 / 0.023 | 6.1% / 6.0% |
| any, + renormalization | | 5.5% / 5.7% |

The 2-segment `ln` matches an exact `ln` at this resolution, so the softmax error is now at the quantization floor; the remaining ~5% is int8 Q/K/V quantization, not the softmax. The same `ln` change is already wanted for RMSNorm and SwiGLU, so one shared RTL change in `tr_ln_alu` serves all three primitives.

**End-to-end, 16-layer clean W8A8 backbone (RMSNorm/SiLU exact), logit corr vs fp16** — 4 prompts (6, 9, 6, 80 tokens):

| attention | France | planet | Einstein | 80-token |
|---|---|---|---|---|
| exact (their model) | 0.9935 | 0.9961 | 0.9914 | 0.9973 |
| int8 Q/K/V, exact softmax | 0.9938 | 0.9950 | 0.9907 | 0.9973 |
| VPU softmax, shipped ln | 0.9916 | 0.9944 | 0.9858 | 0.9960 |
| **VPU softmax, 2-seg ln** | **0.9932** | **0.9953** | **0.9913** | **0.9971** |
| VPU softmax, 2-seg ln, renormalized | 0.9934 | 0.9944 | 0.9927 | 0.9972 |

With the 2-segment `ln`, the VPU softmax is within 0.0001-0.0008 of exact attention on all four prompts and predicts the correct token every time (the shipped `ln` costs 0.002-0.006). **Result: attention/softmax is not a bottleneck.**

**Robustness.** (1) *Static, causal-realizable Q/K/V scales* (per layer-head max from the 6 short prompts, applied to the held-out long prompts): 6.8% vs 6.05% dynamic; 1.5x headroom is worse (8.2%) — the dynamic-per-sequence scales used above would leak future tokens in decode, the static ones do not and cost ~0.8 point. (2) *Clipped-tile skip is essential at long context*: synthetic 1024 keys, 4.1% with skip vs 12.9% without (invisible at <=80 tokens, where it made no difference).

**Hardware / firmware impact.** (a) RTL: `tr_ln_alu` 2-segment ln (shared with RMSNorm/SwiGLU) — the only change to the VPU softmax itself; the tile primitive otherwise stays unchanged. (b) The tile's `z` output (`softmax_hw_model_ex`) must be exposed to the controller (it is modelled but not implemented in RTL/firmware today). (c) Controller work per query row: row max over the int32 accumulators, requant to Q4.4 with a per-head `(mult, shift=20)`, tile-skip test, logsumexp over tile `z` (exp/ln — float here), per-tile rescale, `P.V` accumulate. These controller steps are modelled in float, not as integer firmware; a fixed-point version is not yet validated.

**Not covered / caveats.** Only 4 end-to-end prompts (one long). The cross-tile combine and `P.V` accumulation are float, so integer-controller precision is untested. Attention Q/K/V come from the W8A8 backbone with int8 per-head quantization, not our own calibration. The interaction check (all three together) is in the next paragraph.

**All three of our primitives together** (RMSNorm v2 + SwiGLU v2 + VPU-softmax attention with the 2-segment `ln`, on the clean W8A8 backbone; logit corr vs fp16):

| prompt | all exact (their model) | RMSNorm v2 + SwiGLU v2 | + VPU attention |
|---|---|---|---|
| France | 0.9935 | 0.9768 | **0.9745** |
| largest planet | 0.9961 | 0.9845 | **0.9824** |
| Einstein | 0.9914 | 0.9674 | **0.9654** |
| gold | 0.9944 | 0.9811 | **0.9740** |

Adding the VPU softmax attention costs only 0.002-0.007 on top of the other two primitives, and the correct token is predicted on all four prompts. The whole software-side journey for "our nonlinear primitives on a production W8A8 backbone", on the same first prompt: **0.21** (start) -> 0.55 (SwiGLU fix1 + output precision) -> 0.753 (+ RMSNorm v2) -> 0.977 (+ SwiGLU v2) -> **0.975** (+ VPU-softmax attention), against a ceiling of 0.9935.

**Remaining gap and what is unproven.** The ~0.02 residual vs the exact reference is spread across the three primitives' quantization floors (RMSNorm ~2%, SwiGLU ~5%, int8 Q/K/V ~5%) rather than one bottleneck. Nothing here is in RTL yet; the proposed RTL changes are collected below. Only four short prompts (and the 80-token attention check) were evaluated end to end; accuracy on a real task metric (perplexity/benchmarks) is not measured.

**Consolidated list of proposed hardware changes (all software-validated, none implemented)**
1. `tr_ln_alu`: 2-segment mantissa fit replacing the single-line `log2(1+f)~=f` (+ one rounded multiply instead of three floored shifts) — shared by RMSNorm, SwiGLU, softmax.
2. RMSNorm: log2N pre-shift + 3 extra mean bits into a wider-output `ln` (>=10-bit output, `BITS=FRAC_W+3`), rounded shift/halving, wide `inv_rms` (`exp_eval_raw`), dynamic output shift by `bit_length(inv_rms)` with the shift reported to the consumer as the matmul `x_scale`.
3. SwiGLU: sigmoid chain at `frac_w=6`, gate multiply kept wide (widen `scratch_a`), single requantization with a per-token output gain.
4. Softmax: expose the tile's `z`; controller-side row-max subtraction, Q4.4 requantization, clipped-tile skip, logsumexp over tile `z`, `P.V` accumulation (float-modelled; fixed-point version unvalidated).

---

## 9. Open decisions needing your input

1. **§4 streaming architecture** — which of the four options, before FPGA-stage planning gets concrete.
2. **§5's depth-collapse finding — now conclusively resolved, decision is what to do about it**: calibration/SmoothQuant (scale-choice) weren't the problem — confirmed conclusively by swapping in the production `int8_w8a8` checkpoint's own expertly-calibrated (SmoothQuant+GPTQ) INT8 Linear weights as-is (removing our own calibration as a possible confound entirely: that backbone alone reproduces fp16 at 0.9935 correlation, same predicted token) and finding that OUR hardware's RMSNorm+SiLU approximations STILL collapse it to 0.21 correlation on top of that validated backbone. Both nonlinear primitives individually cost real accuracy (RMSNorm alone: 0.9935→0.85; SiLU alone: →0.59, the bigger single factor) and compound together to near-total loss by layer 15. The ceiling is set by these two hardware primitives' own precision, not by the linear algebra around them. Three ways to go: (a) accept this as a real, documented hardware-precision finding and move to FPGA-adjacent work (§4/§9); (b) revisit "B" from the original SwiGLU plan (the wider BITS=8 `tr_ln_alu` instance, dropped after measuring it unnecessary in isolation on synthetic vectors — exactly the wrong test per this result) plus an analogous precision increase for RMSNorm's own ln/exp tables; (c) drill one level further into SwiGLU's three approximation pieces (flat-alpha sigmoid / the ln step / the saturating cast) before committing to RTL. GPTQ is now conclusively ruled out — it targets linear weight rounding, and the problem was never there.
3. **FPGA-stage demo scope** (§4 option 3) — full autoregressive generation, or a single prefill forward pass, if the streaming redesign in option 1 turns out to be too large a scope addition.
4. **§7's RTL change timing** — implement the `LOG2_N` register now (before continuing the software PoC) or keep using `rmsnorm_hw_wide()`'s Python stand-in until the full Step 2 model is working end to end and the FPGA-bring-up phase makes it unavoidable.

§3 (SwiGLU control-path integration), §5 (calibration), and all of §2's
primitives (tokenizer through LM head, full 16-layer chain) are done — see
§5's finding above for where that leaves overall accuracy. §8 (BOS/RMSNorm)
was found, investigated, and fixed immediately rather than deferred — worth
it, since it turned out to compound through attention-sink heads rather
than stay contained to one token.
