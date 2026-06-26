# ViT Block Architecture — DDP23 PulpeNix

> Covers the software model, C firmware, and the full hardware stack:
> `xbox_xlr_trsoc` (XLR2), `xbox_xlr_dma` (XLR3), `xbox_mfarm`, `xbox_xfarm`, and `xbox`.

---

## 1. ViT Block Overview

The ViT block implements a single **pre-norm** transformer encoder layer targeting the
DDP23 PulpeNix SoC. It is designed around the constraints of the XLR2 accelerator:
INT8 weights, INT8 activations, and a 4×8 (M×N) dot-product tile.

### 1.1 Forward Pass (Pre-Norm Architecture)

```
Input: x[seq_len][dim]  (INT8)

  ┌─ Pre-attention RMSNorm ─────────────────────────────┐
  │  x_norm[s] = rmsnorm(x[s])   per token s            │
  │  (applied per N=8 element group; 2 groups for dim=16)│
  └──────────────────────────────────────────────────────┘
        │
        ▼
  Q[s] = matmul_q(W_Q, x_norm[s])    ┐
  K[s] = matmul_q(W_K, x_norm[s])    ├─ projection, requantize >>proj_shift
  V[s] = matmul_q(W_V, x_norm[s])    ┘

        │
        ▼
  Multi-Head Flash Attention  (per head h, per query token s)
    score = K_h · Q_h[s]  requantized >>score_shift
    attn  = softmax_row(score)  requantized >>attn_shift
    out_h = V_h_T · attn        requantized >>attn_shift
  head_out[s] = concat(out_h over all heads)

        │
        ▼
  proj[s] = matmul_q(W_O, head_out[s])  >>oproj_shift
  x[s]   += proj[s]                     ← residual (original x, not x_norm)

  ┌─ Pre-FFN RMSNorm ───────────────────────────────────┐
  │  x_norm[s] = rmsnorm(x[s])   (post-residual x)      │
  └──────────────────────────────────────────────────────┘
        │
        ▼
  ffn_h[s]   = matmul_gelu_q(W_gate, x_norm[s])  >>ffn_gate_shift
  ffn_out[s] = matmul_q(W_down, ffn_h[s])         >>ffn_down_shift
  x[s]       += ffn_out[s]                         ← residual

Output: x[seq_len][dim]  (INT8)
```

### 1.2 Configuration (VitBlockCfg)

| Parameter      | Default | Meaning                              |
|----------------|---------|--------------------------------------|
| `seq_len`      | 4       | Number of tokens                     |
| `dim`          | 16      | Embedding dimension                  |
| `n_heads`      | 2       | Attention heads                      |
| `head_dim`     | 8       | `dim / n_heads`                      |
| `ffn_dim`      | 32      | FFN hidden dimension                 |
| `proj_shift`   | 7       | Q/K/V projection requantize shift    |
| `score_shift`  | 9       | Attention score requantize shift     |
| `attn_shift`   | 9       | Attention output requantize shift    |
| `oproj_mult`   | 1       | Output projection multiplier         |
| `oproj_shift`  | 7       | Output projection requantize shift   |
| `ffn_gate_shift`| 7      | FFN gate requantize shift            |
| `ffn_down_shift`| 8      | FFN down-projection requantize shift |

proj_shift was set to 7 (not 4) because RMSNorm output values can reach ±64 even
when x_in ∈ [-64,64]; with W ∈ [-8,8] and dim=16 the max accumulator is 8192,
and 8192>>7=64 fits safely within INT8.

### 1.3 RMSNorm Constraint

Hardware RMSNorm (RM_P1..RM_P4, see §5.3) requires **Σx² > ~3000** per N=8
group for the backbone exp to return a non-zero result. This is because the
exp backbone LUT only covers negative Q4.4 inputs; when `ctrl_scalar ≥ 0`
(i.e. the signal is too small), all outputs saturate to zero.

Practical minimum: average |x[i]| ≳ 20 per group. The test uses x_in ∈ [-64,64]
so Σx² is typically 7000–12000, well within the valid range.

### 1.4 Source Files

| File | Role |
|------|------|
| `tools/models/vit_block.py` | Bit-accurate Python reference model |
| `tools/models/rmsnorm.py` | Bit-accurate hardware RMSNorm model |
| `tools/models/flash_attn.py` | Flash attention reference |
| `tools/scripts/testgen/gen_vit_block.py` | Generates `weights.h` |
| `src/ips/pulpenix_sw/apps/vit_block_test/vit_block_test.c` | C firmware test |
| `src/ips/pulpenix_sw/apps/libs/tr_tensor_lib/tr_tensor.c` | Tensor primitives |
| `src/ips/pulpenix_sw/apps/libs/tr_tensor_lib/tr_tensor.h` | API header |

---

## 2. XBOX Hardware Complex

The XBOX is the hardware accelerator complex attached to the PulpeNix RISC-V core.
It exposes two address regions via the APB bus:

```
APB base 0x1A40_0000
  [21:19]=0 → XBOX registers  0x1A40_0000..0x1A40_007C  (32 × 32-bit APB regs)
  [21:19]=1 → XBOX memories   0x1A48_0000..0x1A50_0000  (512 KB, shared SRAM)
```

The XBOX memory region is backed by `NUM_MEMS=2` independent SRAM banks, each
`2^LOG2_LINES_PER_MEM = 256` lines deep (LOG2_LINES_PER_MEM=8). Each SRAM line is
256 bits (8 × 32-bit words = 32 bytes). Each bank is therefore 256 × 32 = 8 KB.
Banks are spaced 32 KB apart in the address map (bits [18:15] select the bank).

The RISC-V core can reach XBOX memory via two paths:
- **APB** (slow, used during boot/init)
- **TCM DMEM** port (fast, direct word-at-a-time memory-mapped I/O — the normal path)

### 2.1 Top-Level Module: `xbox`

```
           APB bus (paddr/pwdata/prdata/psel/penable/pwrite/pready)
                │
           ┌────┴────────────────────────────────────────────────────┐
           │  xbox.sv                                                │
           │                                                         │
           │  APB decoder                                            │
           │    [addr bit 19] = 0 → XBOX regs (xbox_regs[0..31])    │
           │    [addr bit 19] = 1 → XBOX mem (forwarded to mfarm)   │
           │                                                         │
           │  ┌─────────────┐         ┌──────────────────────────┐  │
           │  │  xbox_mfarm │◄────────│       xbox_xfarm         │  │
           │  │  (§3)       │─────────►  XLR0 xbox_xlr_aa        │  │
           │  │  2 SRAM     │         │  XLR1 xbox_xlr_swiglu    │  │
           │  │  banks      │◄────────│  XLR2 xbox_xlr_trsoc(§5) │  │
           │  └─────────────┘         │  XLR3 xbox_xlr_dma   (§6)│  │
           │         ▲                └──────────────────────────┘  │
           │         │ TCM DMEM port (fast path)                     │
           └─────────┼───────────────────────────────────────────────┘
                     │
               RISC-V core (TCM dmem: xbox_dmem_addr/wdata/rdata/…)
```

Key responsibilities of `xbox.sv`:
- **APB address decoding**: routes register vs. memory accesses
- **APB register bank**: 32 × 32-bit `xbox_regs[]` written over APB, broadcast to all XLRs as `host_regs[]`
- **`host_regs_valid_pulse`**: one-cycle strobe per register on APB write; used by XLRs to detect new commands
- **APB read-back mux**: returns accelerator-written values (`host_regs_data_out`) if `host_regs_valid_out` is set, otherwise echoes the APB-written value
- **`pready` handshake**: one-cycle registered ready (`ready <= apb.psel`)

---

## 3. xbox_mfarm — Memory Farm

`xbox_mfarm` is the shared SRAM array that serves both the RISC-V core and the
accelerators. It arbitrates between them using **strict priority to accelerators**:
if an XLR is accessing a bank, any simultaneous CPU access to that same bank is
silently dropped (RTL_SIM prints a conflict warning in this case).

### 3.1 Address Map Inside mfarm

```
19-bit XBOX_MEM address:  [18:15] bank_idx | [14:5] line_idx | [4:2] word_idx | [1:0] byte
```

Each bank covers `2^15 = 32 KB` of address space. With LOG2_LINES_PER_MEM=8 and
8 words per line, the actual SRAM is 256 × 8 × 4 = 8 KB per bank; the upper
address bits [14:13] are unused.

Software address formula used in tr_tensor.c:
```c
// XBOX_TCM_ADDR(mem, line, word) = mem*1024*32 + line*32 + word*4
//   (mfarm maps mem<<15 | line<<5 | word<<2)
```

### 3.2 Arbitration Logic

For each memory bank `i`:
- `xlr_mem_access[i] = xlr_mem_wr[i] || xlr_mem_rd[i]` — driven by xfarm mux
- When `xlr_mem_access[i]=1`: XLR drives addr/data/be/wr/rd → memory
- When `xlr_mem_access[i]=0`: SOC (APB or TCM) drives addr/data/be/wr/rd → memory

SOC write byte-enable:
```
soc_mem_be = soc_be[3:0] << (4 * soc_addr[4:2])
```
This places the 4-byte CPU word into the correct position within the 32-byte line.

### 3.3 Read Data Path

SRAM output `m_8x32_data_out` is always driven back to `xlr_mem_rdata` (read by
xfarm). For CPU reads, the output word is selected via registered mux indices:
```
p_mem_inst_idx    <= soc_addr[18:15]   // which bank
p_word_out_mux_idx <= soc_addr[4:2]    // which word within the line
soc_data_out = mem_inst_data_out[p_mem_inst_idx][p_word_out_mux_idx]
```
This adds one clock cycle of read latency for the CPU path (registered).

### 3.4 TCM vs APB

`tcm_access = xbox_dmem_wvalid || xbox_dmem_rvalid` selects between the two CPU
paths. TCM takes priority: when tcm_access=1, the APB inputs are ignored. In
practice all firmware accesses go through TCM (load/store instructions) rather than
the APB polling path.

---

## 4. xbox_xfarm — Accelerator Farm

`xbox_xfarm` hosts all four XLR instances and connects them to the shared SRAM
bus. It receives a single shared `xlr_mem_*` bus from mfarm and fans out one copy
to each XLR, then arbitrates which XLR wins the bus.

### 4.1 XLR Instances

| Index | Module | Function |
|-------|--------|----------|
| XLR0  | `xbox_xlr_aa` | Sparse/associative array engine |
| XLR1  | `xbox_xlr_swiglu` | SwiGLU activation unit |
| XLR2  | `xbox_xlr_trsoc` | Full tr_soc pipeline (matmul + VPU) |
| XLR3  | `xbox_xlr_dma` | Intra-SRAM line copy engine |

### 4.2 Trigger Mechanism

The trigger path allows a CPU memory write to a specific XBOX address to launch
an XLR without an explicit MMIO write:

```
mfarm → soc_xmem_wr / soc_xmem_addr  (CPU write address, valid for one cycle)
        │
        ▼
xfarm: trig_soc_xmem_wr / trig_soc_xmem_wr_addr  (sampled at posedge clk)
        │
        ├──► each XLR receives (trig_soc_xmem_wr_addr, trig_soc_xmem_wr)
        │    and compares against its own CMD_TRIG_ADDR
        └──► matching XLR fires its FSM
```

The one-cycle sample (`always @(posedge clk)`) gives XLRs a registered, stable
trigger. Each XLR has its own hardcoded `CMD_TRIG_ADDR`.

### 4.3 Memory Bus Arbitration (xfarm)

Priority: **lowest XLR index wins**. The mux is implemented as a for-loop from
`NUM_XLRS-1` down to 0 (last write wins = lowest index wins):

```systemverilog
for (xi = NUM_XLRS-1; xi >= 0; xi--) begin
    if (xi_mem_wr[xi][mi] || xi_mem_rd[xi][mi]) begin
        xlr_mem_addr[mi]  = xi_mem_addr[xi][mi];
        ...
    end
end
```

Simultaneous accesses to **different** banks are allowed (each bank is independent).
Simultaneous accesses to the **same** bank by two XLRs: lower-index XLR wins; the
other gets zero on read, and its write is dropped silently.

### 4.4 Read Data Demux (xfarm)

After a read, each XLR only sees the bus data if it was the one that issued the
read (one cycle earlier, sampled as `xi_mem_rd_s`):

```systemverilog
xi_mem_rdata[xi][mi] = xi_mem_rd_s[xi][mi] ? xlr_mem_rdata[mi] : 0;
```

This prevents XLRs from accidentally seeing each other's read data.

### 4.5 Host Registers Mux

All XLRs see the same `host_regs[]` and `host_regs_valid_pulse[]` (broadcast).
Each XLR is responsible for only responding to the registers it owns (by convention,
not by hardware partitioning). Read-back (`host_regs_data_out[i]`, `host_regs_valid_out[i]`)
is OR-merged: lowest-index XLR asserting a given register wins.

---

## 5. xbox_xlr_trsoc — XLR2 (tr_soc Accelerator)

XLR2 wraps the full `tr_soc_top_int` pipeline: linear dot-product engine →
requantizer → nonlinear VPU. It is the heart of the transformer compute path.

### 5.1 Internal Pipeline of tr_soc_top_int

```
  a_mat[M][N]  b_vec[N]  c_vec[M]
        │           │        │
        ▼           ▼        ▼
  ┌─────────────────────────────────────────┐
  │  dot_product_engine  (M=4, N=8)         │
  │  acc[m] = Σ_n a[m][n]*b[n] + c[m]      │
  │  output: dot_acc_out[M] (INT32)         │
  └─────────────────┬───────────────────────┘
                    │
  ┌─────────────────▼───────────────────────┐
  │  requantize_engine_int  (N=M=4)         │
  │  out[m] = clamp((acc[m]*mult)>>shift,   │
  │                 -128, 127)              │
  │  output: req_vec_out[M] (INT8)          │
  └─────────────────┬───────────────────────┘
                    │
  ┌─────────────────▼───────────────────────┐
  │  VPU crossbar → sram_a[N]              │
  │  lanes 0..M-1: req_vec_out[i]          │
  │  lanes M..N-1: ext_sram_b[i]           │  ← RTL fix: was '0 before
  │           (or ctrl_scratch_a[i])        │
  └─────────────────┬───────────────────────┘
                    │
  ┌─────────────────▼───────────────────────┐
  │  tr_nonlinear_vpu  (N=8)               │
  │  Backbone (ln + exp) + VecMul          │
  │  Controlled by tr_soc_ctrl_int FSM     │
  │  Modes: GELU, Softmax, RMSNorm        │
  └─────────────────┬───────────────────────┘
                    │
              vpu_data_out[N]  (INT8)
```

The crossbar fix (commit dc724d6) allows the full N=8 vector to reach the VPU for
standalone operations (softmax, rmsnorm), by routing `ext_sram_b[M..N-1]` to VPU
lanes that previously were hardwired to zero.

### 5.2 SRAM Memory Layout for XLR2

XLR2 uses MEM0 lines 4–6 for inputs and MEM1 lines 4–5 for output/status.

```
MEM0 line 4  (a_mat):
  word 0: a[0][0..3]   word 1: a[0][4..7]
  word 2: a[1][0..3]   word 3: a[1][4..7]
  word 4: a[2][0..3]   word 5: a[2][4..7]
  word 6: a[3][0..3]   word 7: a[3][4..7]

MEM0 line 5  (b_vec + c_vec):
  word 0: b_vec[0..3]  (INT8 bytes)
  word 1: b_vec[4..7]  (INT8 bytes)
  word 2: c_vec[0]     (INT32)
  word 3: c_vec[1]     (INT32)
  word 4: c_vec[2]     (INT32)
  word 5: c_vec[3]     (INT32)

MEM0 line 6  (ext_sram_b):
  word 0: sram_b[0..3] (INT8 bytes, lanes 0..3)
  word 1: sram_b[4..7] (INT8 bytes, lanes 4..7)

MEM1 line 4  (result):
  word 0: vpu_out[0..3] (INT8)
  word 1: vpu_out[4..7] (INT8)

MEM1 line 5  (trigger / status):
  word 0: CPU write triggers XLR2 (CMD_TRIG_ADDR = 0x080A0)
  word 7: done flag (written 1 by HW when complete; in RTL_SIM, word 1 holds cycle_count)
```

### 5.3 XLR2 FSM and Execution Sequence

```
IDLE
  │ trig_detected (CPU writes XBOX_TCM_ADDR(MEM1,5,0))
  ▼
READ_A → A_ACCESS → A_SAMPLE           (read MEM0 line 4 → a_mat_s)
READ_BX → BX_ACCESS → BX_SAMPLE       (read MEM0 line 5 → b_vec_s, c_vec_s)
READ_SB → SB_ACCESS → SB_SAMPLE       (read MEM0 line 6 → sram_b_s)
INIT_MULT                              (MMIO write REQ_MULT → addr 0x08)
INIT_SHIFT                             (MMIO write REQ_SHIFT → addr 0x0C)
DOT_KICK                               (assert dot_in_valid until dot_in_ready)
DOT_WAIT [16 cycles]                   (waits for dot→requantize pipeline)
VPU_CMD                                (MMIO write CMD → addr 0x00; fires VPU)
VPU_WAIT                               (wait for vpu_out_valid pulse)
WRITE_OUT                              (write vpu_result to MEM1 line 4)
WRITE_DONE                             (write done=1 to MEM1 line 5 word 7)
  │
  ▼
IDLE
```

The 16-cycle `DOT_WAIT` is a conservative fixed delay covering the
dot_product_engine + requantize_engine pipeline latency for M=4, N=8. A future
optimization would expose `req_out_valid` from `tr_soc_top_int` to eliminate this
dead time.

### 5.4 host_regs Control (APB registers, accessed before trigger)

| reg_idx | Name | Direction | Meaning |
|---------|------|-----------|---------|
| 0 | CMD | CPU→XLR2 | 0x01=Softmax, 0x02=GELU, 0x03=RMSNorm |
| 1 | STATUS | XLR2→CPU | tr_soc_ctrl_int status (bit0=busy, bit1=done) |
| 2 | REQ_MULT | CPU→XLR2 | INT32 requantizer multiplier |
| 3 | REQ_SHIFT | CPU→XLR2 | 6-bit requantizer shift |

Values are latched into `latched_cmd`, `latched_req_mult`, `latched_req_shift`
on the `host_regs_valid_pulse` strobe.

### 5.5 VPU Nonlinear Modes

The VPU CMD selects the operation performed on the N=8 element vector by
`tr_soc_ctrl_int`:

**GELU (0x02)**: Element-wise GELU approximation using the backbone exp path.

**Softmax (0x01)**: Row-wise softmax over N=8 elements.
- Pass 1: find max (piped max over sram_a)
- Pass 2: compute exp(x - max) via backbone exp, accumulate sum
- Pass 3: divide each exp by sum (UU vecmul)

**RMSNorm (0x03)**:
- Pass 1: SS MAC: `S = Σ x[i]²` (INT32 dot product, sram_a SS)
- Pass 2: backbone ln: `log_S = tr_ln_alu(S>>4)`, then `reg_scalar_log = -(log_S >> 1)`
  - `tr_ln_alu` computes `ln(xq/2^4)` in Q4.4 (INT8) using MSB normalization + K-map
- Pass 3: backbone exp: `ctrl = reg_scalar_log + CONST_LN_SQRT_N(17)`
  - `CONST_LN_SQRT_N = 17` ≈ `ln(√8) × 16` in Q4.4
  - `InvRMS = (e_a × mantisa) >> 8`  (UU vecmul, scale >>8)
  - exp backbone only valid for negative ctrl_scalar (requires Σx² > ~3000)
- Pass 4: SU vecmul: `out[i] = (x[i] × InvRMS) >> 4`

### 5.6 Software Driver (tr_tensor.c)

The firmware uses `_xlr2_vpu()` as the internal primitive:

```c
static void _xlr2_vpu(const int32_t c[TR_N], uint32_t cmd,
                      uint32_t mult, uint32_t shift, int8_t *out)
{
    *XLR2_DONE = 0;  *XLR2_CMD = cmd;
    *XLR2_REQ_MULT = mult;  *XLR2_REQ_SHIFT = shift;
    for (i = 0; i < TR_M*TR_N; i++) XLR2_AMAT[i] = 0;   // a_mat = 0 (no dot product)
    for (i = 0; i < TR_N;      i++) XLR2_BVEC[i] = 0;   // b_vec = 0
    for (i = 0; i < TR_M;      i++) XLR2_CVEC[i] = c[i]; // c_vec lanes 0..3
    for (i = 0; i < TR_M;      i++) XLR2_SRAMB[i] = 0;  // ext_sram_b[0..3] = 0
    for (i = TR_M; i < TR_N;   i++) XLR2_SRAMB[i] = (int8_t)c[i]; // lanes 4..7
    *XLR2_TRIG = 1;                // triggers XLR2 FSM
    while (!*XLR2_DONE);           // poll MEM1 line5 word7
    for (i = 0; i < TR_N; i++) out[i] = XLR2_RESULT[i];
}
```

Note: `c[0..3]` goes to `c_vec` (via the requantizer path); `c[4..7]` bypasses
the requantizer via `ext_sram_b[4..7]` → crossbar → VPU lanes 4..7.
Setting `a_mat=0` and `b_vec=0` makes the dot product contribute zero, so
`dot_acc = c_vec`, and after requantize (mult=1, shift=0) → `req_vec_out = c`.

---

## 6. xbox_xlr_dma — XLR3 (Intra-SRAM Copy Engine)

XLR3 copies full SRAM lines between any (src_mem, src_line) → (dst_mem, dst_line),
at one line per read+write pair. It is used to implement `tr_dma_copy()` for bulk
weight movement without CPU involvement.

### 6.1 DMA Descriptor Format (MEM0 line 1)

```
word 0: { 22'b0, src_mem[1:0], src_line[7:0] }
word 1: { 22'b0, dst_mem[1:0], dst_line[7:0] }
word 2: { 24'b0, num_lines[7:0] }
```

### 6.2 DMA Trigger and Status Addresses

```
Trigger:  MEM0 line 0 word 0 → CPU write → CMD_TRIG_ADDR = 19'h00000
Done:     MEM1 line 0 word 7 → CPU polls → non-zero = complete
           (MEM1 line 0 word 6 = cycle_count in RTL_SIM)
```

Note: the done flag must be **explicitly cleared** by the CPU (write 0 to
MEM1 line 0 word 7) before triggering a new DMA, since XLR3 does not auto-clear it.

### 6.3 XLR3 FSM

```
IDLE
  │ trig_detected (CPU writes 19'h00000)
  ▼
READ_DESC → DESC_WAIT → DESC_SAMPLE    (latch src_mem, dst_mem, src_line, dst_line, num_lines)
COPY_READ → READ_WAIT → READ_SAMPLE    (read src line into line_buf)
COPY_WRITE                             (write line_buf to dst)
CHECK_MORE
  │ line_ctr < num_lines-1 → COPY_READ (next line)
  │ line_ctr == num_lines-1
  ▼
WRITE_DONE                             (write done=1 to MEM1 line 0 word 7)
  │
  ▼
IDLE
```

Per-line cost: `READ_DESC(3) + [COPY_READ(3) + COPY_WRITE(1) + CHECK_MORE(1)] × N + WRITE_DONE(1)`.
With N lines: approximately `3 + 5N + 1` cycles.

### 6.4 Cross-Bank vs Same-Bank Copy

- **Cross-bank** (`src_mem ≠ dst_mem`): COPY_READ drives MEM0 while COPY_WRITE drives MEM1
  (or vice versa) — no conflict, both happen in parallel (different `xlr_mem_*` buses).
- **Same-bank** (`src_mem == dst_mem`): READ and WRITE alternate — still correct because
  COPY_READ and COPY_WRITE are in separate FSM states (never simultaneously asserted).

### 6.5 Software Driver

```c
void tr_dma_copy(int src_mem, int src_line, int dst_mem, int dst_line, int num_lines) {
    // Write descriptor to MEM0 line 1
    XLR3_DESC_W0 = (src_mem << 0) | (src_line << 2);
    XLR3_DESC_W1 = (dst_mem << 0) | (dst_line << 2);
    XLR3_DESC_W2 = num_lines;
    // Clear done
    XLR3_DONE = 0;
    // Trigger
    XLR3_TRIG = 1;
    while (!XLR3_DONE);
}
```

---

## 7. Complete Signal Flow for tr_rmsnorm

Tracing a full `tr_rmsnorm(x, out, 8)` call through all layers:

```
C firmware (tr_tensor.c):
  1. Cast x[0..7] to int32_t c[8]
  2. Call _xlr2_vpu(c, CMD=0x03, mult=1, shift=0, out)

_xlr2_vpu:
  3. Write cmd=0x03 to XBOX_REG[0]    (→ xbox_regs[0] → host_regs[0] → XLR2 latched_cmd)
  4. Write mult=1 to XBOX_REG[2]      (→ latched_req_mult)
  5. Write shift=0 to XBOX_REG[3]     (→ latched_req_shift)
  6. Write a_mat=0 to MEM0 line 4     (→ mfarm SRAM[0][4])
  7. Write b_vec=0, c_vec=c[0..3] to MEM0 line 5
  8. Write sramb[0..3]=0, sramb[4..7]=c[4..7] to MEM0 line 6
  9. Write anything to MEM1 line 5 word 0 (= XBOX_TCM_ADDR(1,5,0) = 0x080A0)
     → mfarm soc_xmem_wr=1, soc_xmem_addr=0x080A0
     → xfarm trig_soc_xmem_wr=1 (registered next cycle)
     → XLR2 trig_detected=1 → FSM leaves IDLE

XLR2 FSM:
  10. READ_A/BX/SB: reads a_mat, b_vec, c_vec, sram_b from SRAM into registers
  11. INIT_MULT/SHIFT: writes REQ_MULT=1, REQ_SHIFT=0 to tr_soc_top_int MMIO
  12. DOT_KICK: asserts dot_in_valid; dot engine computes acc[m] = 0*0 + c_vec[m]
  13. DOT_WAIT(16): requantizer: req_out[m] = clamp(c[m]>>0, -128, 127) = c[m]
  14. VPU_CMD: writes 0x03 to tr_soc_ctrl_int MMIO → RMSNorm FSM starts
      Crossbar: vpu_sram_a[0..3] = req_vec_out[0..3] = c[0..3]
                vpu_sram_a[4..7] = ext_sram_b[4..7]  = c[4..7]
      → all 8 elements of x[] reach the VPU

tr_soc_ctrl_int (RMSNorm FSM):
  15. RM_P1 (SS MAC):  S = Σ c[i]² over i=0..7    (INT32)
  16. RM_P2 (backbone ln): log_S = tr_ln_alu(S>>4); reg_log = -(log_S>>1)
  17. RM_P3 (backbone exp): ctrl = reg_log + 17; InvRMS = (e_a × mantisa) >> 8
  18. RM_P4 (SU vecmul): out[i] = (c[i] × InvRMS) >> 4
      → vpu_data_out[0..7], vpu_out_valid pulse

XLR2 FSM (continued):
  19. WRITE_OUT: write vpu_data_out[0..7] to MEM1 line 4
  20. WRITE_DONE: write done=1 to MEM1 line 5 word 7

_xlr2_vpu (continued):
  21. Poll XLR2_DONE (MEM1 line 5 word 7) until non-zero
  22. Read XLR2_RESULT[0..7] from MEM1 line 4 → return in out[]
```

---

## 8. Next Steps

See §9 for a prioritized roadmap.

---

## 9. Appendix — Address Formulas

### XBOX register addresses (APB, absolute)
```
XBOX_REG[i] = 0x1A400000 + i*4
  XLR2_CMD      = XBOX_REG[0]   (0x1A400000)
  XLR2_STATUS   = XBOX_REG[1]   (0x1A400004)
  XLR2_REQ_MULT = XBOX_REG[2]   (0x1A400008)
  XLR2_REQ_SHIFT= XBOX_REG[3]   (0x1A40000C)
```

### XBOX memory addresses (TCM, relative to XBOX_MEM base)
```
XBOX_TCM_ADDR(mem, line, word) = mem*(256*32) + line*32 + word*4
  MEM0 base = 0x00000
  MEM1 base = 0x02000  (256 lines × 32 bytes)

XLR2_AMAT      = XBOX_TCM_ADDR(0, 4, 0)  = 0x00080
XLR2_BVEC      = XBOX_TCM_ADDR(0, 5, 0)  = 0x000A0
XLR2_CVEC      = XBOX_TCM_ADDR(0, 5, 2)  = 0x000A8
XLR2_SRAMB     = XBOX_TCM_ADDR(0, 6, 0)  = 0x000C0
XLR2_RESULT    = XBOX_TCM_ADDR(1, 4, 0)  = 0x02080
XLR2_TRIG      = XBOX_TCM_ADDR(1, 5, 0)  = 0x020A0  (CMD_TRIG_ADDR = 19'h080A0)
XLR2_DONE      = XBOX_TCM_ADDR(1, 5, 7)  = 0x020BC

XLR3_TRIG      = XBOX_TCM_ADDR(0, 0, 0)  = 0x00000  (CMD_TRIG_ADDR = 19'h00000)
XLR3_DESC      = XBOX_TCM_ADDR(0, 1, 0)  = 0x00020
XLR3_DONE      = XBOX_TCM_ADDR(1, 0, 7)  = 0x0201C
```