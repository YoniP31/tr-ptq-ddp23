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
│  │  XLR3  xbox_xlr_dma      tiling / DDR DMA engine     │   │
│  │                                                      │   │
│  │  Shared SRAMs: 2 × (1024 lines × 32 bytes = 32 KB)   │   │
│  └──────────────────────────────────────────────────────┘   │
│                                                             │
│  DDR Interface (32 MB)  ←─ model weights                    │
└─────────────────────────────────────────────────────────────┘
```

### XLR2 Compute Primitives (tr_soc_top_int)

| Engine | Operation | Constraint |
|---|---|---|
| `dot_product_engine` | y = A·x + c (INT8 matmul tile) | M=4 output lanes, N=8 input dim |
| `requantize_engine_int` | INT32 → INT8 (multiply + shift) | per tile |
| `tr_nonlinear_vpu` | GELU, Softmax, RMSNorm, SwiGLU | N=8 vector |

---

## Phase 1 — XLR2: XBOX wrapper for tr_soc_top_int

**Goal:** CPU can drive the full compute engine (linear + any nonlinear op) through XBOX memory-mapped interface. Results match the standalone tr_soc_top_int testbench.

### SRAM layout for XLR2

```
MEM0 line 4  : a_mat[4][8]  — 4×8 INT8 matrix tile (32 bytes = 1 full line)
                 word 0: a_mat[0][0..3]   word 1: a_mat[0][4..7]
                 word 2: a_mat[1][0..3]   word 3: a_mat[1][4..7]
                 word 4: a_mat[2][0..3]   word 5: a_mat[2][4..7]
                 word 6: a_mat[3][0..3]   word 7: a_mat[3][4..7]
MEM0 line 5  : b_vec[8] (words 0-1) | c_vec[4×INT32] (words 2-5) | padding
MEM0 line 6  : ext_sram_b[8] (words 0-1) | padding

MEM1 line 4  : vpu_data_out[8] — result written by HW (words 0-1)
MEM1 line 5  : word 0 write → triggers linear engine (dot_in_valid)
               word 7 read  → done flag
```

### host_regs mapping (MMIO control)

```
host_regs[0] write  →  CMD    (0x01=Softmax, 0x02=GELU, 0x03=RMSNorm)
host_regs[1] read   ←  STATUS (mmio_rdata from tr_soc_ctrl_int)
host_regs[2] write  →  REQ_MULT  (INT32 requantizer multiplier)
host_regs[3] write  →  REQ_SHIFT (6-bit requantizer shift)
```

### Trigger address

```
MEM1 line 5 word 0 = 1×1024×32 + 5×32 + 0 = 19'h080A0
```

**Deliverables:**
- `src/ips/xbox/xbox_xlr_trsoc.sv`
- `src/ips/xbox/xbox.f` — updated with tr_soc_top_int dependency chain
- `src/ips/xbox/xbox_xfarm.sv` — XLR2 instantiation
- `src/ips/pulpenix_sw/apps/trsoc_test/trsoc_test.c`

---

## Phase 2 — Software Tensor Library

**Goal:** C library that tiles arbitrary-size matrix operations over the M=4, N=8 hardware, providing a clean API for model runtimes.

```c
// Tiled matrix-vector multiply: y[rows] = A[rows][cols] · x[cols], INT8 in/out
void tr_matmul(int8_t *A, int8_t *x, int8_t *y,
               int rows, int cols, int32_t req_mult, int shift);

// Nonlinear ops (vector of length n, n must be multiple of 8)
void tr_rmsnorm (int8_t *x, int8_t *out, int n);
void tr_softmax  (int8_t *x, int8_t *out, int n);
void tr_gelu     (int8_t *x, int8_t *out, int n);
void tr_swiglu   (int8_t *x, int8_t *g, int8_t *out, int n); // routes to XLR1
```

Each call breaks the input into 4×8 tiles, fires XLR2 per tile, accumulates partial results in registers. `tr_swiglu` routes to XLR1 as the dedicated fast path.

**Deliverable:** `src/ips/pulpenix_sw/apps/libs/tr_tensor/tr_tensor.h` and `tr_tensor.c`

---

## Phase 3 — XLR3: DMA / Tiling Controller

**Goal:** Overlap DDR weight loading with compute. While XLR2 processes tile N, XLR3 streams tile N+1 from DDR into the opposite SRAM region (double-buffering).

Without this, DDR latency (hundreds of cycles per access) stalls XLR2 every tile. With it, steady-state throughput approaches the compute-bound limit.

Key design points:
- XLR3 manages a producer/consumer protocol with XLR2 via shared SRAM flags
- Double-buffer: XLR2 computes on bank A while XLR3 loads bank B, then swap
- Exposes a simple "load weight tile from DDR address X" interface to CPU

**Deliverables:** `src/ips/xbox/xbox_xlr_dma.sv`

---

## Phase 4 — FPGA Synthesis ✅ *current*

**Goal:** Synthesize the full SoC + XBOX onto the target Altera FPGA supported by ddp23.

Steps:
1. Run `ddp23_make APP=trsoc_test XRUN_FLAGS="+define+DDR_INTRFC"` to validate in simulation with real DDR model
2. Open Quartus project (if it exists in the repo) and synthesize
3. Use SignalTap II Logic Analyzer to probe:
   - `cycle_count` in XLR2 (exact latency per op)
   - `trig_soc_xmem_wr` and state machine transitions
   - DDR read/write throughput
4. Measure and report: clock frequency, LUTs, DSPs, BRAMs used, ops/second
5. Compare against simulation results

This step produces the first set of **paper-worthy results**: area, frequency, power.

---

## Phase 5 — Single Transformer Block (ViT)

**Goal:** One full ViT encoder block runs end-to-end in hardware.

```
Input x[192]
  → LayerNorm           (XLR2 RMSNorm, tiled over 192/8 = 24 groups)
  → Q = matmul(W_Q, x)  (XLR2 tiled, 192×192 → 576 tiles of 4×8)
  → K = matmul(W_K, x)
  → V = matmul(W_V, x)
  → scores = Q·Kᵀ/√d    (XLR2 tiled dot products, per attention head)
  → attn  = softmax(scores) (XLR2 Softmax, per row of 192/heads)
  → out   = matmul(attn, V)
  → proj  = matmul(W_O, out)
  → residual add         (CPU)
  → LayerNorm            (XLR2)
  → FFN gate = matmul(W_gate, x) → GELU (XLR2 tiled + VPU)
  → FFN up   = matmul(W_up, x)
  → FFN down = matmul(W_down, FFN_out)
  → residual add         (CPU)
```

**Deliverable:** `apps/vit_block_test/` — single block, fixed small weights, output matches PyTorch INT8 reference within quantization error.

---

## Phase 6 — ViT-Tiny Full Inference

**Goal:** Load real ViT-Tiny weights (5.7M INT8 params) from DDR and classify a test image.

- Quantise ViT-Tiny: PyTorch → post-training INT8 quantisation (per-channel)
- Export weights as binary, load into DDR at simulation time via `slm` stimulus files
- Implement patch embedding (16×16 patches, 196 tokens, dim=192) on RISC-V CPU
- Run 12 transformer blocks via Phase 5 stack
- MLP classification head on CPU
- Validate: top-1/top-5 accuracy on a small test set vs FP32 baseline

This is the **main paper result**: first full transformer forward pass on PULPenix.

---

## Phase 7 — Advanced LLM Concepts

The following are extensions targeted at Llama-style decoder-only models. Each is a self-contained contribution.

### 7a. Flash Attention

Standard attention materialises the full N×N score matrix (O(N²) memory). Flash attention tiles the computation so only one tile of scores exists at a time, reducing memory traffic from O(N²) to O(N).

Implementation: firmware sequence on XLR2 — compute QK^T tile, apply online softmax running stats (max and log-sum-exp accumulator in registers), accumulate weighted V. No new RTL needed; this is a change to the software tiling loop in Phase 2.

Key registers needed per head:
- `running_max`: scalar, updated per column tile
- `running_lse`: log-sum-exp accumulator

### 7b. KV Cache

For autoregressive decoding (generating one token at a time), the K and V projections from previous tokens are reused each step. Without a cache, they are recomputed from scratch each time (O(seq_len²) per token).

Implementation: reserve a DDR region as the KV cache. After each decode step, append the new K and V vectors. On the next step, only the Q projection for the new token is computed; attention scores are computed against the full cached K/V. No new RTL. Pure DDR memory management in software.

### 7c. INT4 / MX Quantisation

The `tr_soc_top_mx.sv` (already in the tr_ptq submodule) implements MX (Microscaling) format, a block floating-point scheme that achieves INT4-equivalent density with better accuracy than naive INT4. It shares a common scale factor across a block of values.

Integration path: wrap `tr_soc_top_mx.sv` as XLR2 alternative (or parameterise the wrapper to select INT vs MX mode). Requires updating the C quantisation pipeline.

### 7d. Sparse Attention / Speculative Decoding

Future extensions beyond the current scope. Reserve XLR3 slot if hardware support is needed; otherwise implement in firmware above the existing primitives.

---

## Repository Structure

```
ddp23_pnx/
├── src/ips/xbox/
│   ├── xbox_xlr_trsoc.sv      ← Phase 1 (linear + nonlinear engine)
│   ├── xbox_xlr_dma.sv        ← Phase 3 (DDR tiling)
│   └── xbox_xlr_swiglu.sv     ← Phase 0 (SwiGLU fast path / benchmark)
├── src/ips/tr_ptq/            ← submodule (tr_soc_top_int, tr_nonlinear_vpu, …)
├── src/ips/pulpenix_sw/apps/
│   ├── trsoc_test/            ← Phase 1 validation
│   ├── vit_block_test/        ← Phase 5 validation
│   ├── vit_inference/         ← Phase 6 full model
│   └── libs/tr_tensor/        ← Phase 2 tensor library
└── docs/
    ├── roadmap.md             ← this file
    └── setup.md
```

---

## Paper Contributions (Planned)

1. **Architecture**: hierarchical INT8 transformer accelerator on open-source RISC-V SoC
2. **Results**: end-to-end ViT-Tiny inference — accuracy vs FP32, throughput, area efficiency
3. **Comparison**: XLR1 (dedicated SwiGLU) vs XLR2 (general VPU) — specialisation tradeoff
4. **Extension**: flash attention as firmware on fixed hardware primitives
5. **Extension**: MX quantisation variant via tr_soc_top_mx
