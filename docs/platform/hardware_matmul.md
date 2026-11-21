# Hardware matmul

Scope: matmul offload to the XBOX MAC array. Audience: firmware and RTL engineers. Status: current.

How the transformer's matmuls are offloaded to the XBOX MAC array. Source: `tr_tensor.c` (firmware),
`tr_matmul_ctrl.sv` + `tr_soc_top_int.sv` (RTL, in the `tr_ptq` submodule),
`xbox_xlr_trsoc.sv` (the XBOX wrapper).

---

## 1. The problem

XLR2's `dot_product_engine` is a MAC array of `M=4` lanes × `N=8` wide (32 INT8
MACs/cycle, INT32 accumulate). The single-tile path only ever runs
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

`tr_soc_top_int` wires it to its dot-product and requantize engines (the
paper-era MX top that shared it is kept at the tag `tr-vpu_rtl-ISCAS-20261013`).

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
Validated by [trsoc_matmul_test](apps.md#trsoc_matmul_test).

## 3. Weight-stationarity

The first cut streamed weights from DDR *per token*, which was DDR-bound (~1.4 MB/s,
CPU-driven) and actually **slower** than scalar. `tr_matmul_ws_hw` fixes it: it
stages each weight row-block into SRAM **once** and fires all tokens against it, so
each weight is read from DDR once, not once per token. Only the small activation
vector is re-staged per token; staging uses 32-bit word writes. This is what makes
the projections and FFN a net win.

## 3b. Raw-accumulator mode

With `host_regs[7]` bit 0 set the sequencer returns the four int32 accumulators of each row-tile (two row-tiles per MEM1 line from line 128) instead of
requantized int8, which is what the W8A8 flow needs; `tr_matmul_hw_raw` / `tr_matmul_hw_raw_ddr` in `tr_tensor.c` split contractions longer than 896
columns into chunks and add the partial sums on the CPU. Attention scores use it too.

## 4. Two correctness details that matter

- **Requant is round-half-up**, not truncation: `Saturate((acc·mult + (1<<(S−1))) >>> S)`.
  The software `_quant` matches it. A truncating reference diverges by ±1 LSB.
- **Stale-done race:** with thousands of back-to-back fires, the `done=0` clear must
  be *observed* before triggering, or the poll reads the previous fire's `done=1`
  and reads stale results. `_mm_fire_block` waits for the clear to land. This only
  surfaced with dense back-to-back fire loops; the sparse single-tile path
  never hit it.
