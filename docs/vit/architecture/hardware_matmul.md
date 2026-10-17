# Hardware Matmul & Attention

Scope: matmul offload to the XBOX MAC array. Audience: firmware and RTL engineers. Status: frozen at the paper snapshot.

How the transformer's heavy compute is offloaded to the XBOX MAC array. This is
the technical companion to [vit_block_architecture.md](vit_block_architecture.md)
(which covers the XBOX hardware stack) and [apps/vit_inference.md](../apps/vit_inference.md)
(which covers the app). Source: `tr_tensor.c` (firmware),
`tr_matmul_ctrl.sv` + `tr_soc_top_int.sv` (RTL, in the `tr_ptq` submodule),
`xbox_xlr_trsoc.sv` (the XBOX wrapper).

---

## 1. The problem

XLR2's `dot_product_engine` is a MAC array of `M=4` lanes × `N=8` wide (32 INT8
MACs/cycle, INT32 accumulate). The single-tile path (`trsoc_test`) only ever runs
one 4×8 tile per trigger, so a full `rows×cols` matmul on the CPU-driven single-tile
path is MMIO-bound and barely faster than scalar C. The win is to let the hardware
**stream the whole contraction** itself.

## 2. Streaming matmul — `CMD=0x04`

`tr_matmul_ctrl.sv` is a small, format-agnostic sequencer added next to XLR2's
existing datapath (it drives the *same* `dot_product_engine` + `requantize_engine`,
no duplication). Given `num_row_tiles` and `num_ctiles`, it:

1. Streams the `num_ctiles` column tiles of one output row-tile through the MAC
   array, `clear_acc=1` on the first tile (init the INT32 accumulator) and
   `clear_acc=0` on the rest (accumulate) — so an arbitrary-length contraction
   accumulates in hardware.
2. Captures the requantized result on the `num_ctiles`-th requant-valid (a
   latency-independent count, robust to pipeline depth), advances to the next
   row-tile, repeats.
3. A `mem_valid` handshake lets it tolerate the SRAM read latency.

It is shared by both `tr_soc_top_int` (INT) and `tr_soc_top_mx` (MX) tops; the
datapath (requant format) differs, the sequencer does not.

### The XBOX wrapper (`xbox_xlr_trsoc.sv`)

Selects the sequencer on `CMD=0x04` and services its SRAM traffic. Memory layout
(all lines are plain row-major byte copies, so firmware staging is trivial):

| Region | Bank / line | Contents |
|---|---|---|
| A tiles (weights) | MEM0, `16 + (row_tile·num_ctiles + ctile)` | 4×8 INT8 submatrix, byte `8m+k` |
| B tiles (activation) | MEM1, `16 + ctile` | 8 INT8, byte `i` |
| Results | MEM1, `128 + row_tile` | 4 INT8 mantissas |

Dims/scales come from `host_regs`: `[4]`=row-tiles, `[5]`=ctiles, `[2]`=req_mult,
`[3]`=req_shift, `[0]`=`0x04`.

### Firmware entry points (`tr_tensor.c`)

- `tr_matmul_hw(A, x, y, rows, cols, mult, shift)` — A in TCDM.
- `tr_matmul_ddr_hw(ddr_W, x, y, …)` — A streamed from DDR.
- `tr_matmul_ws_hw(ddr_W, X_all, Y_all, n_tokens, …)` — **weight-stationary,
  multi-token** (see below).

All three are numerically identical to the scalar `tr_matmul`
(`clamp((acc·mult) >> shift)`), tile the output in SRAM-sized blocks, and fall back
to software for shapes that don't fit (`rows%4`, `cols%8`, `cols/8 > 112`).
Validated by [apps/trsoc_matmul_test](../apps/README.md#trsoc_matmul_test).

## 3. Weight-stationarity

The first cut streamed weights from DDR *per token*, which was DDR-bound (~1.4 MB/s,
CPU-driven) and actually **slower** than scalar. `tr_matmul_ws_hw` fixes it: it
stages each weight row-block into SRAM **once** and fires all tokens against it, so
each weight is read from DDR once, not once per token. Only the small activation
vector is re-staged per token; staging uses 32-bit word writes. This is what makes
the projections and FFN a net win, and it is used for Phase-1 (K/V) and Phase-3
(FFN) in `tr_vit_block_ddr`.

## 4. Attention on the accelerator

Flash/online attention doesn't map to this hardware (streaming softmax + INT64
accumulation, and the VPU softmax is an 8-element one-shot). Instead attention is
**materialized per query token** (one 197-score row at a time — never the N×N
matrix):

1. `scores = Kₕ · Qₕ` — CPU INT32 dot products.
2. **Max-normalized** weights: `p_j = round(exp_lut[max−s_j]·127/2²⁴) ∈ [0,127]`.
   Max-normalizing (largest weight = 127) preserves resolution; a sum-normalized
   softmax would crush a spread 197-way distribution to 0/1 and lose the signal.
3. `outₕ = Vₕᵀ · p` on the MAC array (`_attn_av_hw`) — Vᵀ staged weight-stationary
   per head, `seq` zero-padded to 200.

The `÷Σp` normalization is folded into a **per-token dynamic requant multiplier**
(`_attn_av_mult`, `MULT = round(127·attn_mult·2²⁴ / (Σp·2^attn_shift))`, `SHIFT=24`).
Host-validated to within **±1 LSB** of `tr_flash_attn_query`. This moves the
O(seq²) attention matmuls onto the MAC array and removes the INT64 inner loop.

## 5. Two correctness details that matter

- **Requant is round-half-up**, not truncation: `Saturate((acc·mult + (1<<(S−1))) >>> S)`.
  The software `_quant` matches it. A truncating reference diverges by ±1 LSB.
- **Stale-done race:** with thousands of back-to-back fires, the `done=0` clear must
  be *observed* before triggering, or the poll reads the previous fire's `done=1`
  and reads stale results. `_mm_fire_block` waits for the clear to land. This only
  surfaced with the dense attention/FFN fire loops; the sparse single-tile path
  never hit it.

## 6. Result

Everything except the CPU-side score dot products and row-softmax runs on the
accelerator (matmul, attention AV, GELU, RMSNorm). On the 10 MHz FPGA build,
per-block time went 48.6 s (scalar) → 34.7 s (weight-stationary matmul) → 17.4 s
(hardware attention), with the class held (the ±1-LSB attention delta is within the
INT8 model's own noise — see [known_issues.md](../../platform/known_issues.md)). The 10 MHz
clock is the remaining ceiling; true real-time is out of reach on this device.
