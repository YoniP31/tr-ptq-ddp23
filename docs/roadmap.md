# Project Roadmap — Quantized Transformer Inference on FPGA

## Vision

Build a general-purpose INT8 transformer inference engine on the PULPenix RISC-V FPGA platform, demonstrated first on ViT-Tiny and extended toward Llama-style decoder models. All compute happens through the XBOX accelerator framework; the RISC-V CPU handles orchestration, tiling loops, and weight streaming.

The architecture is hierarchical and model-agnostic: hardware provides primitives, software composes them into any transformer variant.

---

## Hardware Architecture

```
┌─────────────────────────────────────────────────────────────┐
│  PULPenix SoC  (RI5CY RISC-V)                               │
│                                                             │
│  ┌──────────────────────────────────────────────────────┐   │
│  │  XBOX Accelerator Framework                          │   │
│  │                                                      │   │
│  │  XLR0  xbox_xlr_aa       reference / scratch         │   │
│  │  XLR1  xbox_xlr_swiglu   dedicated SwiGLU fast path  │   │
│  │  XLR2  xbox_xlr_trsoc    tr_soc_top_int wrapper      │   │
│  │                          (linear + requant + VPU)    │   │
│  │  XLR3  xbox_xlr_dma      intra-SRAM DMA / tiling     │   │
│  │                                                      │   │
│  │  Shared SRAMs: 2 × (256 lines × 32 bytes = 8 KB)     │   │
│  └──────────────────────────────────────────────────────┘   │
│                                                             │
│  DDR Interface (32 MB)  ←─ model weights                    │
└─────────────────────────────────────────────────────────────┘
```

### XLR2 Compute Primitives (tr_soc_top_int)

| Engine | Operation | Constraint |
|---|---|---|
| `dot_product_engine` | y = A·x + c  (INT8 matmul tile) | M=4 output lanes, N=8 input dim |
| `requantize_engine_int` | INT32 → INT8  (multiply + shift) | per tile |
| `tr_nonlinear_vpu` | GELU, Softmax, RMSNorm | N=8 vector; RMSNorm requires Σx² > ~3000 |

---

## Status

| Phase | Description | Status |
|-------|-------------|--------|
| 1 | XLR2: xbox_xlr_trsoc RTL | ✅ Done |
| 2 | Software tensor library (tr_tensor) | ✅ Done |
| 3 | XLR3: xbox_xlr_dma RTL | ✅ Done |
| 4 | Single ViT block — matmul + GELU + softmax | ✅ Done |
| 4b | Flash attention (online softmax, no N×N matrix) | ✅ Done |
| 4c | Pre-norm RMSNorm in ViT block | ✅ Done |
| 5 | Multi-block inference + real ViT input | ✅ Done |
| 6 | DDR weight loading + FPGA bring-up | ✅ Done |
| 7 | Full ViT-Tiny inference on FPGA (real image, on-accelerator) | ✅ Done |
| 8 | Hardware matmul + on-accelerator attention (streaming CMD=0x04, weight-stationary, materialized AV) | ✅ Done |
| 9 | INT8 calibration quality (activation/residual rescaling for RMSNorm range, per-channel scales) | 🔲 Next |
| 10 | Further optimizations (see §8) | 🔲 Future |

> Full inference runs end-to-end on the accelerator with a real image; the
> classification is input-dependent but not yet accurate — the INT8 model's
> activations fall below the hardware RMSNorm valid range and saturate, a
> **calibration** limitation (Phase 9), not a datapath bug. See
> [known_issues.md](known_issues.md) and [architecture/hardware_matmul.md](architecture/hardware_matmul.md).

---

## Phase 1 — XLR2 ✅

XBOX wrapper for `tr_soc_top_int`. CPU drives the full compute engine (linear + nonlinear) via XBOX memory-mapped interface.

**Deliverables:** `xbox_xlr_trsoc.sv`, `xbox_xfarm.sv` update, `trsoc_test.c`

---

## Phase 2 — Software Tensor Library ✅

C library tiling arbitrary-size matrix operations over the M=4, N=8 hardware.

```c
void tr_matmul        (int8_t *A, int8_t *x, int8_t *y, int rows, int cols, int32_t mult, int shift);
void tr_matmul_gelu   (int8_t *A, int8_t *x, int8_t *y, int rows, int cols, int32_t mult, int shift);
void tr_matmul_softmax(int8_t *A, int8_t *x, int8_t *y, int rows, int cols, int32_t mult, int shift);
void tr_rmsnorm       (int8_t *x, int8_t *out, int n);
void tr_softmax       (int8_t *x, int8_t *out, int n);
void tr_gelu          (int8_t *x, int8_t *out, int n);
void tr_softmax_row   (int8_t *x, int8_t *out, int n);
void tr_flash_attn_query(...);
void tr_dma_copy      (int src_mem, int src_line, int dst_mem, int dst_line, int num_lines);
```

**Deliverables:** `libs/tr_tensor_lib/tr_tensor.h`, `tr_tensor.c`

---

## Phase 3 — XLR3: DMA ✅

Intra-SRAM line copy engine. Copies N full 32-byte lines between any (src_mem, src_line) → (dst_mem, dst_line). Foundation for double-buffering in the tiling loop.

**Deliverables:** `xbox_xlr_dma.sv`

---

## Phase 4 — Single ViT Block ✅

Pre-norm transformer encoder block running end-to-end in simulation.

```
x[seq_len][dim]
  → rmsnorm(x)                (XLR2, per N=8 group)
  → Q, K, V = matmul(W_*, x_norm)  (tr_matmul, tiled)
  → flash attention            (tr_flash_attn_query, CPU + softmax_row)
  → proj = matmul(W_O, attn_out)
  → x += proj                  (residual)
  → rmsnorm(x)                 (pre-FFN norm)
  → ffn_h = matmul_gelu(W_gate, x_norm)
  → ffn_out = matmul(W_down, ffn_h)
  → x += ffn_out               (residual)
```

Config: seq_len=4, dim=16, n_heads=2, ffn_dim=32. Quantization scales calibrated analytically.

**Deliverables:** `vit_block_test.c`, `vit_block.py`, `rmsnorm.py`, `flash_attn.py`, `gen_vit_block.py`

---

## Phase 5 — Multi-Block + Real ViT Input ✅

**Goal:** Chain multiple ViT blocks and feed real image patch tokens as input.

### 5a. Multi-block stack

- Implement `tr_vit_block()` as a reusable C function taking `x[seq_len][dim]` + pointers to the 6 weight matrices + all quantization scales.
- Allocate weight matrices per layer (from DDR or SRAM depending on size).
- Stack N_LAYERS calls: output of block n is input to block n+1.
- Verify the RMSNorm valid-range constraint (Σx² > 3000) is maintained across residual accumulations. If not, adjust quantization scales so activations stay in the required dynamic range.
- Python reference: chain `forward()` calls in `vit_block.py` and compare.

### 5b. Real ViT-Tiny input

- ViT-Tiny: image 224×224, 16×16 patches → 196 tokens, dim=192, n_heads=3, ffn_dim=768, 12 layers.
- Patch embedding: linear projection of flattened 16×16×3=768-pixel patch → dim=192 (CPU matmul or XLR2).
- Add [CLS] token prepend.
- Add positional embeddings (element-wise add, CPU).
- Feed token sequence through the block stack.
- Quantization of patch embedding output needs calibration (§5c).

### 5c. Calibration mode

- Run a set of representative images through the float Python model and collect per-layer activation distributions.
- Determine `req_mult` / `req_shift` per operation from the activation statistics (per-tensor or per-channel).
- Encode the calibrated scales into the C application as constants (or load from DDR alongside weights).
- No manual tuning of shifts: the calibration pass sets them automatically.

---

## Phase 6 — DDR Weight Loading + FPGA Bring-up ✅

**Goal:** Load real ViT-Tiny INT8 weights from DDR and run one block on physical FPGA.

### 6a. Weight packing and DDR layout

- Export PyTorch INT8 weights as row-major binary blobs (one file per weight matrix).
- Pack into DDR using the existing `slm` stimulus format for simulation, and a flat binary for FPGA (loaded via JTAG or SD card depending on the board).
- DDR address map: allocate a fixed region per weight tensor, documented in a header `weight_layout.h`.

### 6b. Weight loading in firmware

- Implement `tr_load_weights(ddr_addr, sram_mem, sram_start_line, rows, cols)` using existing DDR lib.
- For a full ViT-Tiny block (W_Q etc. each 192×192 = 36 KB), weights do not fit in the 8 KB SRAM banks simultaneously. Strategy: tile the matmul and stream weight tiles from DDR into SRAM one at a time. XLR3 DMA is used for intra-SRAM movement; DDR→SRAM goes through the CPU-driven DDR lib.
- Double-buffering: while XLR2 computes on tile N in bank A, the CPU loads tile N+1 from DDR into bank B. After XLR2 finishes, swap banks. This overlaps DDR latency with compute (see §8.2).

### 6c. FPGA synthesis and bring-up

1. Synthesize `ddp23_pnx` in Quartus with XLR2 and XLR3 included.
2. Verify timing closure at target clock (check tr_soc_top_int critical paths — the backbone exp pipeline is the deepest).
3. Use SignalTap II to probe:
   - `cycle_count` in XLR2 (actual latency per op on silicon timing)
   - `trig_soc_xmem_wr` and FSM state transitions
   - DDR read throughput from the DDR lib
4. Run `vit_block_test` on FPGA and compare output against simulation golden.
5. Measure and report: clock frequency, LUTs, DSPs, BRAMs, ops/second, power.

---

## Phase 7 — Full ViT-Tiny Inference ✅

**Goal:** Load real ViT-Tiny weights (5.7M INT8 params) from DDR and classify a test image.

- Quantise ViT-Tiny: PyTorch → post-training INT8 quantisation (per-channel, calibration from Phase 5c).
- Export weights as binary, load into DDR at simulation time via `slm` stimulus files.
- Implement patch embedding (16×16 patches, 196 tokens, dim=192) on RISC-V CPU.
- Run 12 transformer blocks via Phase 5 stack, streaming weights from DDR per layer.
- MLP classification head on CPU.
- Validate: top-1/top-5 accuracy on a small test set vs FP32 baseline.

This is the **main paper result**: first full transformer forward pass on PULPenix.

---

## Phase 8 — Optimizations & Architecture Choices 🔲  *next*

These are independent improvements that can be taken in any order after Phase 7 runs.
Each has a concrete implementation path and a measurable impact.

### 8.1 Eliminate Fixed DOT_WAIT in XLR2

**What:** `xbox_xlr_trsoc` waits a hardcoded 16-cycle count between `DOT_KICK` and `VPU_CMD` to let the dot+requantize pipeline drain.

**Why it hurts:** 16 cycles is conservative for M=4, N=8 but will not be conservative for other tile sizes. It also adds unnecessary latency to every XLR2 invocation.

**Fix:** Expose `req_out_valid` from `tr_soc_top_int` as an output port. Have `xbox_xlr_trsoc` wait on that signal instead of counting. This reduces per-tile latency and makes the XLR2 wrapper tile-size agnostic.

**Impact:** ~5–10 cycle saving per tile. For a 192×192 matmul (576 tiles), ~3000–6000 cycle reduction.

---

### 8.2 Double-Buffering: Overlap DDR Load with XLR2 Compute

**What:** While XLR2 is executing on weight tile N (in SRAM bank A), the CPU loads weight tile N+1 from DDR into SRAM bank B. When XLR2 finishes, swap roles.

**Why it matters:** DDR access latency can be hundreds of cycles per access; without pipelining, XLR2 sits idle while the CPU fetches weights. Double-buffering hides this latency.

**Architecture choice:**
- Bank A = active compute buffer, Bank B = prefetch buffer. Swap pointers after each tile.
- XLR3 DMA handles SRAM-to-SRAM copies (e.g. B→A when tiles are the same SRAM bank).
- DDR→SRAM goes through the CPU DDR lib, which cannot currently run concurrently with XLR2 (same CPU). Options:
  - Add a hardware DDR→SRAM DMA engine (new XLR or extend XLR3).
  - Use the existing DDR lib in a polling loop interleaved with XLR2 invocations (software pipelining).

**Impact:** Can approach compute-bound performance; DDR latency becomes effectively free once pipelined.

---

### 8.3 Fused RMSNorm + Q/K/V Projection

**What:** The current flow is: rmsnorm (XLR2, standalone) → read results from SRAM → matmul_q for Q (XLR2, with new tile). The SRAM read-back between the two is an unnecessary round-trip.

**Fix:** After the RMSNorm VPU pass writes `vpu_data_out` to MEM1 line 4, immediately trigger the next XLR2 call using those results as the input vector (c_vec). The requantizer output from rmsnorm feeds directly into the projection dot product without CPU intervention.

**Architecture choice:** This requires the XLR2 FSM to support a "chain" trigger mode: on completing a VPU op, immediately read the result from MEM1 line 4 and start the next dot product without returning to IDLE. Needs RTL change in `xbox_xlr_trsoc`.

---

### 8.4 Tiling Strategy: Weight Layout for SRAM Efficiency

**What:** For a matmul `y[rows] = A[rows][cols] · x[cols]` tiled in M=4 row tiles and N=8 column tiles, the weight matrix A must be accessed in a specific order. If A is stored row-major, each M=4 tile read fetches 4 rows of N=8 bytes each = one full SRAM line per tile. This is optimal.

**Architecture choice:** Always store weight matrices transposed (W_Q^T etc.) if the access pattern is column-major, so that the SRAM line width (32 bytes = N=8 × M=4 tiles) aligns with the access granularity. Benchmark both layouts for ViT-Tiny to find the optimal packing.

---

### 8.5 Multi-Head Attention Parallelism

**What:** Currently attention heads are processed sequentially: head 0 fully completes, then head 1 starts. K_h and V_h for head 1 are in the same SRAM region that was just used for head 0 — there is no prefetch.

**Fix:** While XLR2 computes flash attention for head h, use XLR3 to copy K_{h+1} and V_{h+1} slices from their source location into the other SRAM bank. When head h finishes, the data for head h+1 is already in place.

**Dependency:** Requires XLR2 and XLR3 to operate on different SRAM banks simultaneously (they already can — mfarm priority arbitration handles this).

---

### 8.6 Bias / LayerScale via c_vec

**What:** Modern ViT variants (DeiT-III, ViT-22B) use per-channel learnable scales after RMSNorm. The `c_vec[M]` accumulator input to XLR2 is currently set to the INT32 softmax accumulator or to zero. It can instead carry a bias vector.

**Fix:** For a projection `y = W·x_norm + b`, load b[0..3] into `c_vec[0..3]` and b[4..7] into `ext_sram_b[4..7]` before triggering XLR2. No RTL change needed — this is purely a software convention.

---

### 8.7 INT4 / MX Quantization

**What:** `tr_soc_top_mx.sv` (in the tr_ptq submodule) implements Microscaling (MX) block floating-point. A shared scale factor across a block of values gives INT4-equivalent density with better accuracy than naive INT4.

**Architecture choice:** Two options:
- Wrap `tr_soc_top_mx.sv` as an alternative XLR2 backend, selectable at synthesis time.
- Parameterise `xbox_xlr_trsoc` to accept `tr_soc_top_int` or `tr_soc_top_mx` as a generate parameter.

**Impact:** ~2× weight density → ~2× DDR bandwidth improvement → potentially 2× throughput once compute-bound.

---

### 8.8 Flash Attention: Extend to Causal / Masked ✅ Partial

**What:** The current `tr_flash_attn_query` implements full bidirectional attention (all tokens attend to all). For autoregressive (causal) models, only the past tokens are attended to.

**Fix:** Add a `causal` flag to `tr_flash_attn_query` / `flash_attn_query`. When set, skip tiles where `t > s` (future tokens). No hardware change needed — this is a loop bound change in software.

---

### 8.9 KV Cache for Autoregressive Decoding

**What:** For token-by-token generation, K and V for all previous tokens are recomputed from scratch at each step without a cache (O(seq_len²) cost per token).

**Fix:** Reserve a DDR region as the KV cache. After each decode step, append the new K and V vectors at position `[step]`. On the next step, only compute Q for the new token; flash attention scores against the full cached K/V. XLR3 DMA can append new K/V entries without CPU involvement.

**Impact:** Reduces per-decode-step cost from O(seq_len) matmuls to O(1) projections + O(seq_len) attention.

---

### 8.10 Calibration: Automated Scale Selection

**What:** All `req_mult`/`req_shift` values are currently hand-tuned for the test dimensions. For a real model deployment, these must be calibrated from data.

**Architecture choice:**
- Run 100–1000 representative inputs through the float Python model.
- Collect per-layer activation min/max (or percentile clipping for outlier robustness).
- Fit INT8 scale = `max_abs / 127`; derive `req_shift = floor(log2(scale))`, `req_mult = round(scale * 2^shift / max_abs)`.
- Emit a `scales.h` file analogous to `weights.h`, included by the C application.
- Consider per-channel quantization for projection matrices (different scale per output row), which requires storing `rows` scale factors and calling XLR2 once per M=4 tile with the tile-specific scale.

---

### 8.11 Patch Embedding Acceleration

**What:** Patch embedding is a 768→192 matmul (or 768×3→192 for RGB) over 196 tokens. Each token requires 196 × (192/4) = 9408 XLR2 tile invocations total. Currently this runs on the CPU.

**Fix:** Use `tr_matmul` (already tiled via XLR2) for patch embedding. The weight matrix W_patch[192][768] is large (147 KB) and must be streamed from DDR tile by tile.

**Architecture choice:** Patch embedding can be fused with the positional embedding add by adding the positional embedding vector as the `c_vec` bias in the final tile of each patch projection.

---

### 8.12 Activation Sparsity Exploitation

**What:** After GELU, a significant fraction of activations are zero or near-zero. Skipping tiles where the input is known to be zero can reduce compute.

**Architecture choice:** Add a sparsity check in the tiling loop: before loading a weight tile for an input vector tile that is all-zero, skip the XLR2 call. This requires an efficient `memcmp` or a dedicated hardware zero-detect. For ViT (where GELU activations are ~30–50% zero in practice), this could save 15–25% of FFN compute.

---

### 8.13 XLR Bus Contention Management

**What:** `xbox_xfarm` uses strict priority (XLR0 > XLR1 > XLR2 > XLR3). If two XLRs access the same SRAM bank simultaneously, the lower-priority one loses its access silently with no retry.

**Architecture choice:** For Phase 6 bring-up, the firmware must be designed so XLR2 and XLR3 never access the same bank simultaneously (double-buffering on different banks achieves this). A more robust long-term fix is adding a retry/backpressure signal to xfarm so the losing XLR reissues its request rather than dropping it.

---

### 8.14 Clock Gating and Power

**What:** On FPGA, power dissipation tracks activity. The tr_nonlinear_vpu contains combinational backbone paths (ln + exp) that toggle even when idle.

**Architecture choice:** Add an `enable` gating signal to `tr_nonlinear_vpu` (and its sub-blocks) controlled by the FSM in `tr_soc_ctrl_int`. Only enable the backbone when it is actively computing. This is a straightforward RTL change and can meaningfully reduce dynamic power during matmul-only phases.

---

### 8.15 Multi-Core Scaling

**What:** PULPenix supports multiple RI5CY cores (cluster mode). Each core could independently drive its own XBOX-like accelerator, or cores could cooperatively tile a large matmul across the shared SRAM.

**Architecture choice:** Two directions:
- **Data parallelism**: different cores process different tokens (rows of x), each with its own XLR2 invocation. Requires per-core XBOX instances or time-multiplexed access.
- **Pipeline parallelism**: core 0 handles attention, core 1 handles FFN, passing activations through shared SRAM. Requires a lightweight inter-core barrier mechanism.

This is a long-term research direction; the current single-core design is the baseline.

---

## Repository Structure

```
ddp23_pnx/
├── src/ips/xbox/
│   ├── xbox.sv                ← top-level: APB decoder, mfarm + xfarm integration
│   ├── xbox_mfarm.sv          ← shared SRAM banks + CPU/XLR arbitration
│   ├── xbox_xfarm.sv          ← XLR instantiation, bus mux, priority arbitration
│   ├── xbox_xlr_trsoc.sv      ← XLR2: tr_soc_top_int wrapper (matmul + VPU)
│   ├── xbox_xlr_dma.sv        ← XLR3: intra-SRAM line DMA
│   ├── xbox_xlr_swiglu.sv     ← XLR1: dedicated SwiGLU
│   └── xbox_xlr_aa.sv         ← XLR0: reference / scratch
├── src/ips/tr_ptq/            ← submodule: tr_soc_top_int, tr_nonlinear_vpu, …
├── src/ips/pulpenix_sw/apps/
│   ├── trsoc_test/            ← XLR2 standalone validation
│   ├── rmsnorm_test/          ← hardware RMSNorm unit test
│   ├── vit_block_test/        ← single pre-norm ViT encoder block
│   ├── vit_inference/         ← Phase 7 full model (planned)
│   └── libs/tr_tensor_lib/    ← tensor primitive library
├── tools/
│   ├── models/                ← bit-accurate Python reference models
│   │   ├── vit_block.py
│   │   ├── rmsnorm.py
│   │   └── flash_attn.py
│   └── scripts/               ← test data generators
│       ├── gen_vit_block.py
│       └── gen_rmsnorm_test.py
└── docs/
    ├── roadmap.md                  ← this file
    ├── setup.md
    └── vit_block_architecture.md   ← detailed hardware + software description
```

---

## Paper Contributions (Planned)

1. **Architecture**: hierarchical INT8 transformer accelerator on open-source RISC-V SoC
2. **Results**: end-to-end ViT-Tiny inference — accuracy vs FP32, throughput, area efficiency
3. **Comparison**: XLR1 (dedicated SwiGLU) vs XLR2 (general VPU) — specialisation tradeoff
4. **Extension**: flash attention as pure firmware on fixed hardware primitives
5. **Extension**: MX quantisation variant via tr_soc_top_mx
6. **Extension**: double-buffering DDR↔SRAM to approach compute-bound throughput