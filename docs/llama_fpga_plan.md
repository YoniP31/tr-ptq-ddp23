# Plan: From ViT-Tiny to a Quantized LLaMA Model on FPGA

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
| RMSNorm (opcode `0x03`) | ✅ Done, already the *only* norm this hardware has — no `tr_layernorm` exists anywhere, by design | `tr_rmsnorm.sv`, `tr_soc_ctrl_int.sv` `RM_P1..RM_P4` |
| Softmax (opcode `0x01`) | ✅ Done | `tr_soc_ctrl_int.sv` `SM_P1..SM_P4` |
| GELU (opcode `0x02`) | ✅ Done, **not needed for LLaMA** (SwiGLU replaces the GELU-MLP) | `tr_soc_ctrl_int.sv` `GL_P1..GL_P3` |
| Flash attention (software) | ✅ Done, bidirectional only | `tools/models/flash_attn.py`, `tr_flash_attn_query` |
| Causal masking | 🟡 Partial — flagged in `roadmap.md` §8.8, `causal` loop-bound change not yet implemented | — |
| SwiGLU datapath | ✅ Done, standalone, validated via `swiglu_test` app | `tr_swiglu.sv` |
| SwiGLU as XBOX accelerator | ✅ Done, but isolated on XLR1 — unreachable from `tr_soc_ctrl_int`'s opcode dispatch | `xbox_xlr_swiglu.sv` |
| **SwiGLU opcode in `tr_soc_ctrl_int`** | 🔲 **Missing — next immediate task, before this plan's phases start** | — |
| RoPE (rotary position embeddings) | 🔲 Nonexistent, software or hardware (confirmed by repo-wide grep) | — |
| KV cache | 🔲 Nonexistent, design sketch only (`roadmap.md` §8.9) | — |
| Tokenizer / embedding table / LM head | 🔲 Nonexistent | — |
| Per-channel INT8 calibration methodology | ✅ Done and validated on ViT-Tiny; math is model-agnostic, script is ViT-Tiny-specific | `calibrate_vit_tiny.py` |
| FPGA bring-up flow (Quartus, DDR load, JTAG/UART) | ✅ Done, proven end-to-end on ViT-Tiny | [fpga_synthesis.md](fpga_synthesis.md) |
| On-board DDR capacity | 32 MB (fixed board resource) | — see §4, this is the critical constraint for this plan specifically |

---

## 3. Immediate next step (before this plan's phases begin)

Per your instruction, this happens first, separately from the phased plan below:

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

### Step 2 — `tools/models/llama32.py` golden model (software PoC core)
New module, analogous to `vit_tiny.py`. Reuses directly, unmodified: `matmul_q`, `quant`, `saturating_add` (`tools/infra/quant.py`), `rmsnorm_hw` (already exists, ViT-Tiny never used it — this is its first real consumer), `flash_attn_query`/`flash_attn_head` (`tools/models/flash_attn.py`, already generic on seq_len/head_dim). New, model-specific: embedding lookup, RoPE application to Q/K, GQA head-grouping (4 query heads per KV head, vs. ViT-Tiny's 1:1), SwiGLU FFN block (replacing GELU-MLP), LM head matmul + argmax/sampling. No patch embedding, no CLS token, no learned positional embeddings (replaced by RoPE) — these ViT-Tiny-specific pieces simply don't carry over.

### Step 3 — Causal attention masking
Finish `roadmap.md` §8.8: add the `causal` flag to `flash_attn_query`, skip `t > s` tiles. Needed because LLaMA is an autoregressive decoder — required even for the software PoC, not just FPGA.

### Step 4 — RoPE
Pure CPU math (sin/cos rotation of Q/K per position, same category of operation as ViT-Tiny's CPU-side positional-embedding add) — no new hardware primitive needed, this is a software-only addition to Step 2.

### Step 5 — Calibration
Port the per-channel calibration *methodology* (not the ViT-Tiny-specific script) from `calibrate_vit_tiny.py` to the LLaMA weights. Starting point to evaluate before a from-scratch float-calibration pass: parse the already-published per-channel weight scales directly out of the downloaded `int8_w8a8` checkpoint's `compressed-tensors` metadata — its weight quantization (static, symmetric, per-channel) is structurally close to ours; its activation quantization (dynamic per-token) is not, so activation/score scales still need deriving the way they were for ViT-Tiny (percentile/nats-domain analysis from `calibrate_vit_tiny.py`'s `_derive_score_scales` pattern), run against the fp16 checkpoint.

### Step 6 — Tokenizer / embedding / LM head (software PoC)
Tokenization and detokenization run on the host (cheap, no need for acceleration) using the HF tokenizer already bundled with both downloaded checkpoints. Embedding lookup is a row-gather, not a matmul — trivial in software. The LM head (hidden→vocab, 2048×128256) is the one expensive new matmul this model has that ViT-Tiny didn't — tiles the same way other projections do via `tr_matmul`, just much larger (see §4 for why this is the memory-side risk, separate from the compute-side tiling which works unchanged).

### Step 7 — KV cache
Implement `roadmap.md` §8.9's sketch concretely for this model: DDR region per layer, `[seq_len][n_kv_heads][head_dim]` for K and V, appended per decode step. Small relative to weight traffic (see §4) — not the bottleneck here.

### Step 8 — Accuracy validation against both baselines
Correlate the hardware-faithful INT8 golden model against the fp16 reference (per-layer, same block-by-block correlation methodology used throughout the ViT-Tiny debugging), and compare end-task accuracy/perplexity against the published `int8_w8a8` numbers from §1 as the external target band.

### Step 9 — FPGA bring-up
Only after Steps 1–8 pass in software. Reuses the proven Quartus/Cyclone IV E flow ([fpga_synthesis.md](fpga_synthesis.md)) unchanged for synthesis/programming — the new work here is resolving §4 (weight streaming at this scale) and wiring the SwiGLU opcode's control-path integration (§3) into the same `xbox_xlr_trsoc` dispatch ViT-Tiny already uses on real hardware.

---

## 6. Open decisions needing your input

1. **§4 streaming architecture** — which of the four options, before FPGA-stage planning gets concrete.
2. **Calibration starting point** (Step 5) — reuse `int8_w8a8`'s published per-channel weight scales as a shortcut, or re-derive everything from the fp16 model the way ViT-Tiny did, for a cleaner "fully our own calibration" story in the thesis.
3. **FPGA-stage demo scope** (§4 option 3) — full autoregressive generation, or a single prefill forward pass, if the streaming redesign in option 1 turns out to be too large a scope addition.

Nothing above is started yet except the checkpoint downloads (§1) and the investigation that produced the status table in §2. Next action is §3 (SwiGLU into the control path), per your instruction.
