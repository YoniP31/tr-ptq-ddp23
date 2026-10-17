#include "tr_tensor.h"
#include <ddr_lib.h>
#include <bm_printf.h>

// Per-phase profiling of tr_vit_block_ddr.  Build with -DTR_PROFILE_PHASES to
// print, per encoder block, the cycles spent in each sub-phase (rmsnorm+K/V,
// Q-proj, K/V-slice build, flash attention, O-proj, FFN).  Uses the free-running
// cycle counter (must already be enabled by the app).
#ifdef TR_PROFILE_PHASES
#include <cycle_count_access.h>
#define PH_NOW()         get_cycle_count()
#define PH_ACC(acc, t0)  do { (acc) += (uint32_t)(get_cycle_count() - (t0)); } while (0)
#else
#define PH_NOW()         (0u)
#define PH_ACC(acc, t0)  do { (void)(t0); } while (0)
#endif

// TR_DEEP_DEBUG: dump full INT8 vectors at each pipeline stage (input ->
// RMSNorm -> K/V/Q projection) for ONE token, block 0 only, so they can be
// diff'd element-by-element against the RTL-verified reference model
// (tools/infra/tr_math_hw.py) instead of the [:4]-sample TR_VIT_DEBUG gives.
// Scoped to stages that don't need other tokens' data (no attention output
// yet) -- see docs/platform/known_issues.md for why (attention needs all-token K/V,
// too much to dump in one pass; this narrows the search before going there).
// TR_DEBUG_TOKEN selects which token (default 1 = first real image patch;
// token 0 = CLS, doesn't depend on the image).
#ifdef TR_DEEP_DEBUG
#ifndef TR_DEBUG_TOKEN
#define TR_DEBUG_TOKEN 1
#endif
static void _dbg_dump(const char *label, const int8_t *v, int n)
{
    bm_printf("[DEEPDBG] %s (%d):", label, n);
    for (int i = 0; i < n; i++) {
        if (i % 16 == 0) bm_printf("\n  ");
        bm_printf(" %d", (int)v[i]);
    }
    bm_printf("\n");
}
#endif

// Define TR_VIT_DEBUG at build time to dump the token-0 datapath
// (X_norm / Q / attention / FFN) from tr_vit_block_ddr — useful for bringing up
// new quantization scales or diagnosing a zeroed/garbled weight stream.
// Pass it through INCDIR (reaches the libs build), e.g. INCDIR="-DTR_VIT_DEBUG".

// ── XBOX hardware addresses ───────────────────────────────────────────────────
// XLR2 (xbox_xlr_trsoc) SRAM layout:
//   MEM0 line 4  : a_mat[4][8]   INT8, row-major (32 bytes)
//   MEM0 line 5  : b_vec[8]      INT8 (bytes 0-7) | c_vec[4] INT32 (bytes 8-23)
//   MEM0 line 6  : ext_sram_b[8] INT8 (bytes 0-7)
//   MEM1 line 4  : vpu_data_out[8] INT8 result
//   MEM1 line 5  : word 0 write → trigger | word 7 read → done
// host_regs (APB 0x1A400000):
//   reg 0 = CMD (0x01=Softmax 0x02=GELU 0x03=RMSNorm)
//   reg 2 = REQ_MULT, reg 3 = REQ_SHIFT

#define XBOX_TCM_BASE  0x00200000u
#define XBOX_APB_BASE  0x1A400000u

#define _TCM(mem, line, word) \
    (XBOX_TCM_BASE + (unsigned)(mem)*1024*32 + (unsigned)(line)*32 + (unsigned)(word)*4)

#define XLR2_AMAT   ((volatile int8_t  *) _TCM(0, 4, 0))
#define XLR2_BVEC   ((volatile int8_t  *) _TCM(0, 5, 0))
#define XLR2_CVEC   ((volatile int32_t *) _TCM(0, 5, 2))
#define XLR2_SRAMB  ((volatile int8_t  *) _TCM(0, 6, 0))
#define XLR2_RESULT ((volatile int8_t  *) _TCM(1, 4, 0))
#define XLR2_TRIG   ((volatile uint32_t*) _TCM(1, 5, 0))
#define XLR2_DONE   ((volatile uint32_t*) _TCM(1, 5, 7))

#define XLR2_REG(n) ((volatile uint32_t*)(XBOX_APB_BASE + (unsigned)(n)*4))
#define XLR2_CMD       XLR2_REG(0)
#define XLR2_REQ_MULT  XLR2_REG(2)
#define XLR2_REQ_SHIFT XLR2_REG(3)

#define CMD_SOFTMAX  0x01u
#define CMD_GELU     0x02u
#define CMD_RMSNORM  0x03u
#define CMD_MATMUL   0x04u

// Llama operators (host-sequenced over 8-lane tiles; see docs/llama/hardware-spec.md)
#define CMD_RMS_SUM_FIRST  0x07u   // RMSNorm sum of squares, first tile (clears the accumulator)
#define CMD_RMS_SUM_NEXT   0x08u   // RMSNorm sum of squares, next tile
#define CMD_RMS_SCALE      0x09u   // RMSNorm scale: mean, ln, exp -> inv_rms register (once per row)
#define CMD_RMS_APPLY      0x0Au   // RMSNorm apply, one tile
#define XLR2_RMS_LOG2N     XLR2_REG(6)   // log2(RMSNorm row length)

// ── Streaming matmul (CMD=0x04) SRAM layout — mirrors xbox_xlr_trsoc.sv ───────
// A-tiles : MEM0 line MM_A_BASE + (row_tile*num_ctiles + ctile), linear order.
//           Each 32-byte line holds a TR_M×TR_N INT8 submatrix, row-major
//           (byte 8*m+k = A[row_tile*4+m][ctile*8+k]).
// B-tiles : MEM1 line MM_B_BASE + ctile.  Byte i = x[ctile*8 + i] (TR_N bytes).
// Results : MEM1 line MM_OUT_BASE + row_tile.  Byte m = y[row_tile*4 + m].
// host_regs[4] = num output row-tiles (rows/TR_M), [5] = num ctiles (cols/TR_N).
#define MM_A_BASE_LINE    16   // MEM0
#define MM_B_BASE_LINE    16   // MEM1
#define MM_OUT_BASE_LINE  128  // MEM1
#define MM_A_MAX_LINES    (256 - MM_A_BASE_LINE)     // MEM0 A-tile capacity
#define MM_OUT_MAX_TILES  (256 - MM_OUT_BASE_LINE)   // MEM1 result-tile capacity
#define MM_MAX_CTILES     (MM_OUT_BASE_LINE - MM_B_BASE_LINE) // B must not hit results

#define MM_A_LINE(i)   ((volatile int8_t*) _TCM(0, MM_A_BASE_LINE   + (i),  0))
#define MM_B_LINE(ct)  ((volatile int8_t*) _TCM(1, MM_B_BASE_LINE   + (ct), 0))
#define MM_OUT_LINE(r) ((volatile int8_t*) _TCM(1, MM_OUT_BASE_LINE + (r),  0))

#define XLR2_MM_ROWS   XLR2_REG(4)   // num output row-tiles
#define XLR2_MM_CTILES XLR2_REG(5)   // num contraction tiles

// ── Internal: fire XLR2 with c[TR_N] as the full N-wide VPU input ────────────
// Lanes 0..M-1 : c[i] (INT32) → requantizer → vpu_sram_a[i]
// Lanes M..N-1 : c[i] (cast INT8) → XLR2_SRAMB[i] → vpu_sram_a[i]  (RTL fix)
// XLR2_SRAMB[0..M-1] is zeroed so vpu_sram_b is not contaminated.
// Writes TR_N results to out[0..N-1].
static void _xlr2_vpu(const int32_t c[TR_N], uint32_t cmd,
                      uint32_t mult, uint32_t shift,
                      int8_t *out)
{
    int i;

    *XLR2_DONE      = 0;
    *XLR2_CMD       = cmd;
    *XLR2_REQ_MULT  = mult;
    *XLR2_REQ_SHIFT = shift;

    for (i = 0; i < TR_M * TR_N; i++) XLR2_AMAT[i]  = 0;
    for (i = 0; i < TR_N;         i++) XLR2_BVEC[i]  = 0;
    for (i = 0; i < TR_M;         i++) XLR2_CVEC[i]  = c[i];
    for (i = 0; i < TR_M;         i++) XLR2_SRAMB[i] = 0;
    for (i = TR_M; i < TR_N;      i++) XLR2_SRAMB[i] = (int8_t)c[i];

    *XLR2_TRIG = 1;
    while (!*XLR2_DONE);

    for (i = 0; i < TR_N; i++) out[i] = XLR2_RESULT[i];
}

// ── Software saturating quantize ─────────────────────────────────────────────
static inline int8_t _quant(int32_t acc, int32_t mult, int shift)
{
    // Match requantize_engine_int exactly: round-half-up (bias = 1<<(S-1), 0 if
    // S==0) then arithmetic right shift, then saturate.  This keeps the scalar
    // path bit-identical to the XBOX hardware requantizer.
    int32_t bias = (shift > 0) ? (1 << (shift - 1)) : 0;
    int32_t q = (acc * mult + bias) >> shift;
    if (q >  127) q =  127;
    if (q < -128) q = -128;
    return (int8_t)q;
}


// ── tr_tensor_init ────────────────────────────────────────────────────────────
void tr_tensor_init(void) { /* reserved */ }

// ── tr_matmul ─────────────────────────────────────────────────────────────────
// Pure software INT32 accumulation + software quantize → INT8.
// Max safe accumulator value: 127 * 127 * cols ≤ 2^31-1 for cols ≤ 132860. Safe.
void tr_matmul(const int8_t *A, const int8_t *x, int8_t *y,
               int rows, int cols, int32_t req_mult, int req_shift)
{
    int r, c, m, rm;
    for (r = 0; r < rows; r += TR_M) {
        int32_t acc[TR_M] = {0, 0, 0, 0};
        rm = (rows - r < TR_M) ? rows - r : TR_M;

        for (c = 0; c < cols; c++) {
            int32_t xc = (int32_t)x[c];
            for (m = 0; m < rm; m++)
                acc[m] += (int32_t)A[(r + m) * cols + c] * xc;
        }

        for (m = 0; m < rm; m++)
            y[r + m] = _quant(acc[m], req_mult, req_shift);
    }
}

// ── Hardware streaming matmul (XBOX CMD=0x04) ────────────────────────────────
// The tr_soc_top_int sequencer accumulates the full contraction in the INT32
// MAC array and requantizes once, so the CPU only stages tiles and reads rows.
//
// Because the XBOX SRAM (256 lines × 32 B per mem) is far smaller than a full
// weight matrix, the output row-tiles are processed in blocks: for a contraction
// of CT ctiles, MEM0 holds up to MM_A_MAX_LINES/CT row-tiles at once.  The
// activation vector x is staged once (it is common to every row-tile) and reused
// across all blocks.

// Pack one A-tile (TR_M rows × TR_N cols) into SRAM line `line`.
// src[m*row_stride + k] is element A[row m][col k] of the tile.
static void _mm_pack_a_tile(int line, const int8_t *src, int row_stride)
{
    volatile int8_t *al = MM_A_LINE(line);
    for (int m = 0; m < TR_M; m++)
        for (int k = 0; k < TR_N; k++)
            al[m * TR_N + k] = src[m * row_stride + k];
}

// Stage B = x (CT tiles), program requant + CMD, return the row-block size.
static int _mm_prologue(const int8_t *x, int CT, int32_t req_mult, int req_shift)
{
    for (int ct = 0; ct < CT; ct++) {
        volatile int8_t *bl = MM_B_LINE(ct);
        for (int i = 0; i < TR_N; i++) bl[i] = x[ct * TR_N + i];
    }
    *XLR2_REQ_MULT  = (uint32_t)req_mult;
    *XLR2_REQ_SHIFT = (uint32_t)req_shift;
    *XLR2_CMD       = CMD_MATMUL;

    int rt_block = MM_A_MAX_LINES / CT;                 // A-tile capacity (MEM0)
    if (rt_block > MM_OUT_MAX_TILES) rt_block = MM_OUT_MAX_TILES;
    if (rt_block < 1) rt_block = 1;
    return rt_block;
}

// Diagnostic: incremented whenever a CMD=0x04 fire fails to signal done within
// the poll budget (i.e. the hardware sequencer hung).  Cleared by firmware.
volatile uint32_t tr_mm_timeout_count = 0;

// Program dims for a block of nrt row-tiles, fire CMD=0x04, read back results.
static void _mm_fire_block(int nrt, int CT, int rt0, int8_t *y)
{
    *XLR2_MM_ROWS   = (uint32_t)nrt;
    *XLR2_MM_CTILES = (uint32_t)CT;

    // Clear the done flag and WAIT for the clear to land in SRAM before firing.
    // Without this, back-to-back fires race: the done=0 write is still in flight
    // when the poll below starts, so it reads the PREVIOUS fire's done=1, treats
    // this fire as instantly complete, and reads stale/garbage results.  (The
    // single-tile matmul path fires sparsely enough that it never exposed this.)
    *XLR2_DONE = 0;
    { volatile uint32_t g = 0;
      while (*XLR2_DONE) { if (++g >= 2000000u) break; } }

    *XLR2_TRIG      = 1;
    // Bounded poll: a real fire completes in well under a few thousand cycles;
    // this budget is orders of magnitude larger, so it only trips on a hang.
    { volatile uint32_t to = 0;
      while (!*XLR2_DONE) { if (++to >= 2000000u) { tr_mm_timeout_count++; break; } } }

    for (int lrt = 0; lrt < nrt; lrt++) {
        volatile int8_t *ol = MM_OUT_LINE(lrt);
        for (int m = 0; m < TR_M; m++)
            y[(rt0 + lrt) * TR_M + m] = ol[m];
    }
}

void tr_matmul_hw(const int8_t *A, const int8_t *x, int8_t *y,
                  int rows, int cols, int32_t req_mult, int req_shift)
{
    // Hardware requires exact tiling and a contraction that leaves room for the
    // result region in MEM1.  Anything else falls back to the scalar path.
    if ((rows % TR_M) || (cols % TR_N) || (cols / TR_N) > MM_MAX_CTILES) {
        tr_matmul(A, x, y, rows, cols, req_mult, req_shift);
        return;
    }
    const int CT = cols / TR_N;
    const int RT = rows / TR_M;
    int rt_block = _mm_prologue(x, CT, req_mult, req_shift);

    for (int rt0 = 0; rt0 < RT; rt0 += rt_block) {
        int nrt = (RT - rt0 < rt_block) ? RT - rt0 : rt_block;
        for (int lrt = 0; lrt < nrt; lrt++) {
            // First row of this tile-row, column 0.
            const int8_t *arow0 = A + (long)(rt0 + lrt) * TR_M * cols;
            for (int ct = 0; ct < CT; ct++)
                _mm_pack_a_tile(lrt * CT + ct, arow0 + ct * TR_N, cols);
        }
        _mm_fire_block(nrt, CT, rt0, y);
    }
}

// ── Internal: software accumulate → hardware VPU (shared by fused ops) ───────
static void _matmul_hw_vpu(const int8_t *A, const int8_t *x, int8_t *y,
                            int rows, int cols,
                            int32_t mult, int shift, uint32_t cmd)
{
    int r, c, m, rm;
    for (r = 0; r < rows; r += TR_M) {
        int32_t acc[TR_N] = {0,0,0,0,0,0,0,0};
        int8_t  tmp[TR_N];
        rm = (rows - r < TR_M) ? rows - r : TR_M;

        for (c = 0; c < cols; c++) {
            int32_t xc = (int32_t)x[c];
            for (m = 0; m < rm; m++)
                acc[m] += (int32_t)A[(r + m) * cols + c] * xc;
        }

        // acc[TR_M..TR_N-1] stay 0 → SRAMB[M..N-1]=0 → sram_a[M..N-1]=0
        _xlr2_vpu(acc, cmd, (uint32_t)mult, (uint32_t)shift, tmp);
        for (m = 0; m < rm; m++) y[r + m] = tmp[m];
    }
}

void tr_matmul_gelu(const int8_t *A, const int8_t *x, int8_t *y,
                    int rows, int cols, int32_t req_mult, int req_shift)
{
    _matmul_hw_vpu(A, x, y, rows, cols, req_mult, req_shift, CMD_GELU);
}

void tr_matmul_softmax(const int8_t *A, const int8_t *x, int8_t *y,
                       int rows, int cols, int32_t req_mult, int req_shift)
{
    _matmul_hw_vpu(A, x, y, rows, cols, req_mult, req_shift, CMD_SOFTMAX);
}

void tr_matmul_rmsnorm(const int8_t *A, const int8_t *x, int8_t *y,
                       int rows, int cols, int32_t req_mult, int req_shift)
{
    _matmul_hw_vpu(A, x, y, rows, cols, req_mult, req_shift, CMD_RMSNORM);
}

// ── Standalone nonlinear ops ──────────────────────────────────────────────────
// Each INT8 input is widened to INT32 and fed as c[TR_N].
// Lanes 0..M-1 go through the requantizer (mult=1, shift=0 = identity).
// Lanes M..N-1 route via XLR2_SRAMB → sram_a (RTL fix), so all N lanes carry
// real data. Reduction ops (softmax, rmsnorm) now correctly operate over N=8.

void tr_gelu(const int8_t *x, int8_t *out, int n)
{
    int i, m, rm;
    for (i = 0; i < n; i += TR_N) {
        int32_t c[TR_N] = {0,0,0,0,0,0,0,0};
        int8_t  tmp[TR_N];
        rm = (n - i < TR_N) ? n - i : TR_N;
        for (m = 0; m < rm; m++) c[m] = (int32_t)x[i + m];
        _xlr2_vpu(c, CMD_GELU, 1, 0, tmp);
        for (m = 0; m < rm; m++) out[i + m] = tmp[m];
    }
}

void tr_softmax(const int8_t *x, int8_t *out, int n)
{
    int i, m, rm;
    for (i = 0; i < n; i += TR_N) {
        int32_t c[TR_N] = {0,0,0,0,0,0,0,0};
        int8_t  tmp[TR_N];
        rm = (n - i < TR_N) ? n - i : TR_N;
        for (m = 0; m < rm; m++) c[m] = (int32_t)x[i + m];
        _xlr2_vpu(c, CMD_SOFTMAX, 1, 0, tmp);
        for (m = 0; m < rm; m++) out[i + m] = tmp[m];
    }
}

void tr_rmsnorm(const int8_t *x, int8_t *out, int n)
{
    int i, m, rm;
    for (i = 0; i < n; i += TR_N) {
        int32_t c[TR_N] = {0,0,0,0,0,0,0,0};
        int8_t  tmp[TR_N];
        rm = (n - i < TR_N) ? n - i : TR_N;
        for (m = 0; m < rm; m++) c[m] = (int32_t)x[i + m];
        _xlr2_vpu(c, CMD_RMSNORM, 1, 0, tmp);
        for (m = 0; m < rm; m++) out[i + m] = tmp[m];
    }
}

// ── Llama RMSNorm (cmds 0x07..0x0A) ──────────────────────────────────────────
// Issue one command. v != NULL stages 8 INT8 values with the usual convention
// (a_mat = b_vec = 0, c_vec[0..3] = v[0..3], ext_sram_b[4..7] = v[4..7]); v == NULL
// issues the command without staging (0x09). Waits for done and, if out != NULL,
// reads the 8 result bytes. a_mat/b_vec/ext_sram_b[0..3] must already be zero.
static void _xlr2_cmd(uint32_t cmd, const int8_t *v, int8_t *out)
{
    int i;
    *XLR2_DONE      = 0;
    *XLR2_CMD       = cmd;
    *XLR2_REQ_MULT  = 1;
    *XLR2_REQ_SHIFT = 0;
    if (v) {
        for (i = 0; i < TR_M; i++) XLR2_CVEC[i]  = (int32_t)v[i];
        for (i = TR_M; i < TR_N; i++) XLR2_SRAMB[i] = v[i];
    }
    *XLR2_TRIG = 1;
    while (!*XLR2_DONE);
    if (out) for (i = 0; i < TR_N; i++) out[i] = XLR2_RESULT[i];
}

int tr_rmsnorm_row(const int8_t *x, int8_t *out, int n)
{
    int t, i, log2n = 0, tiles = n / TR_N;

    if (n < TR_N || (n & (n - 1))) return -1;       // power of two, at least one tile
    while ((1 << log2n) < n) log2n++;

    for (i = 0; i < TR_M * TR_N; i++) XLR2_AMAT[i]  = 0;
    for (i = 0; i < TR_N;         i++) XLR2_BVEC[i]  = 0;
    for (i = 0; i < TR_M;         i++) XLR2_SRAMB[i] = 0;

    *XLR2_RMS_LOG2N = (uint32_t)log2n;
    for (t = 0; t < tiles; t++)                        // pass 1: sum of squares
        _xlr2_cmd(t ? CMD_RMS_SUM_NEXT : CMD_RMS_SUM_FIRST, x + t * TR_N, 0);
    _xlr2_cmd(CMD_RMS_SCALE, 0, 0);                    // inv_rms
    for (t = 0; t < tiles; t++)                        // pass 2: apply
        _xlr2_cmd(CMD_RMS_APPLY, x + t * TR_N, out + t * TR_N);
    return 0;
}

// ── XLR3: intra-SRAM copy engine ─────────────────────────────────────────────
// Descriptor layout in MEM0 line 1:
//   word 0 = (src_line << 2) | src_mem
//   word 1 = (dst_line << 2) | dst_mem
//   word 2 = num_lines
// Trigger: write to MEM0 line 0 word 0
// Done:    MEM1 line 0 word 7 != 0

#define XLR3_DESC_W0  ((volatile uint32_t*) _TCM(0, 1, 0))
#define XLR3_DESC_W1  ((volatile uint32_t*) _TCM(0, 1, 1))
#define XLR3_DESC_W2  ((volatile uint32_t*) _TCM(0, 1, 2))
#define XLR3_TRIG     ((volatile uint32_t*) _TCM(0, 0, 0))
#define XLR3_DONE     ((volatile uint32_t*) _TCM(1, 0, 7))
#define XLR3_CYCLES   ((volatile uint32_t*) _TCM(1, 0, 6))

void tr_dma_copy(int src_mem, int src_line, int dst_mem, int dst_line, int num_lines)
{
    *XLR3_DONE   = 0;
    *XLR3_DESC_W0 = (uint32_t)((src_line << 2) | (src_mem & 0x3));
    *XLR3_DESC_W1 = (uint32_t)((dst_line << 2) | (dst_mem & 0x3));
    *XLR3_DESC_W2 = (uint32_t)(num_lines & 0xFF);
    *XLR3_TRIG   = 1;
    while (!*XLR3_DONE);
}

// ── DDR weight loader ─────────────────────────────────────────────────────────
// Streams num_rows rows from DDR into XBOX SRAM (one SRAM line per row).
// Each row must fit in 32 bytes (num_cols <= 32); rows are zero-padded in SRAM.
// Uses existing DDR controller (CPU-driven, 16 bytes/transaction).
void tr_load_weights(uint32_t ddr_addr, int sram_mem, int sram_start_line,
                     int num_rows, int num_cols)
{
    (void)num_cols; // rows always fill one 32-byte SRAM line; padding is uninitialised
    for (int r = 0; r < num_rows; r++) {
        volatile unsigned int *soc_addr =
            (volatile unsigned int*) _TCM((unsigned)sram_mem,
                                          (unsigned)(sram_start_line + r), 0);
        // 32 bytes = 8 words = 2 × 4-word chunks (load_from_ddr granularity)
        load_from_ddr(soc_addr, (volatile unsigned int)(ddr_addr + (uint32_t)r * 32),
                      8, 0);
    }
}

// ── tr_softmax_row ────────────────────────────────────────────────────────────
// Q24 fixed-point exp(-k) LUT where k = max(x)-x[i] in [0..255].
// exp(-k) < 2^-24 for k >= 18, so entries 18..255 are 0.
static const uint32_t _exp_lut[256] = {
    16777216u,  6171993u,  2270549u,   835288u,   307285u,   113044u,    41587u,    15299u,
        5628u,     2070u,      762u,      280u,      103u,       38u,       14u,        5u,
           2u,        1u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
           0u,        0u,        0u,        0u,        0u,        0u,        0u,        0u,
};

void tr_softmax_row(const int8_t *x, int8_t *out, int n)
{
    int i;
    int8_t vmax = x[0];
    for (i = 1; i < n; i++)
        if (x[i] > vmax) vmax = x[i];

    uint64_t sum = 0;
    for (i = 0; i < n; i++)
        sum += _exp_lut[(uint8_t)((int)vmax - (int)x[i])];

    if (sum == 0) {
        for (i = 0; i < n; i++) out[i] = 0;
        return;
    }

    for (i = 0; i < n; i++) {
        uint64_t e = _exp_lut[(uint8_t)((int)vmax - (int)x[i])];
        int32_t q = (int32_t)((e * 127u + sum / 2u) / sum);
        if (q > 127) q = 127;
        if (q <   0) q = 0;
        out[i] = (int8_t)q;
    }
}

// ── tr_vit_block ──────────────────────────────────────────────────────────────
// One complete pre-norm ViT encoder block, in-place on x[seq_len * dim].
// Mirrors vit_block_test.c but is parameterised so N layers can be stacked.
void tr_vit_block(int8_t *x,
                  const int8_t *W_Q, const int8_t *W_K, const int8_t *W_V,
                  const int8_t *W_O, const int8_t *W_gate, const int8_t *W_down,
                  const TrVitBlockCfg *cfg)
{
    int s, h, d;
    const int seq_len = cfg->seq_len;
    const int dim     = cfg->dim;
    const int n_heads = cfg->n_heads;
    const int ffn_dim = cfg->ffn_dim;
    const int head_dim = dim / n_heads;

    int8_t x_norm  [dim];
    int8_t Q       [seq_len * dim];
    int8_t K       [seq_len * dim];
    int8_t V       [seq_len * dim];
    int8_t head_out[seq_len * dim];
    int8_t ffn_h   [seq_len * ffn_dim];
    int8_t ffn_out [seq_len * dim];

    // Pre-attention RMSNorm + Q, K, V projections
    for (s = 0; s < seq_len; s++) {
        tr_rmsnorm(x + s * dim, x_norm, dim);
        tr_matmul(W_Q, x_norm, Q + s * dim, dim, dim, cfg->proj_mult, cfg->proj_shift);
        tr_matmul(W_K, x_norm, K + s * dim, dim, dim, cfg->proj_mult, cfg->proj_shift);
        tr_matmul(W_V, x_norm, V + s * dim, dim, dim, cfg->proj_mult, cfg->proj_shift);
    }

    // Multi-head flash attention
    for (h = 0; h < n_heads; h++) {
        int hb = h * head_dim;
        int8_t K_h  [seq_len * head_dim];
        int8_t V_h_T[head_dim * seq_len];

        for (s = 0; s < seq_len; s++)
            for (d = 0; d < head_dim; d++) {
                K_h  [s * head_dim + d] = K[s * dim + hb + d];
                V_h_T[d * seq_len  + s] = V[s * dim + hb + d];
            }

        for (s = 0; s < seq_len; s++) {
            int8_t Q_h_s[head_dim];
            int8_t out_h[head_dim];
            for (d = 0; d < head_dim; d++)
                Q_h_s[d] = Q[s * dim + hb + d];
            tr_flash_attn_query(Q_h_s, K_h, V_h_T, out_h,
                                seq_len, head_dim,
                                cfg->score_mult, cfg->score_shift,
                                cfg->attn_mult,  cfg->attn_shift);
            for (d = 0; d < head_dim; d++)
                head_out[s * dim + hb + d] = out_h[d];
        }
    }

    // Output projection + residual
    for (s = 0; s < seq_len; s++) {
        int8_t proj[dim];
        tr_matmul(W_O, head_out + s * dim, proj, dim, dim,
                  cfg->oproj_mult, cfg->oproj_shift);
        tr_add(x + s * dim, proj, dim);
    }

    // Pre-FFN RMSNorm + FFN + residual
    for (s = 0; s < seq_len; s++) {
        tr_rmsnorm(x + s * dim, x_norm, dim);
        tr_matmul_gelu(W_gate, x_norm, ffn_h + s * ffn_dim, ffn_dim, dim,
                       cfg->ffn_gate_mult, cfg->ffn_gate_shift);
        tr_matmul(W_down, ffn_h + s * ffn_dim, ffn_out + s * dim, dim, ffn_dim,
                  cfg->ffn_down_mult, cfg->ffn_down_shift);
        tr_add(x + s * dim, ffn_out + s * dim, dim);
    }
}

// ── tr_add ─────────────────────────────────────────────────────────────────────
void tr_add(int8_t *x, const int8_t *b, int n)
{
    int i;
    for (i = 0; i < n; i++) {
        int32_t s = (int32_t)x[i] + (int32_t)b[i];
        if (s >  127) s =  127;
        if (s < -128) s = -128;
        x[i] = (int8_t)s;
    }
}

// ── DDR-streaming matmul variants ────────────────────────────────────────────
// Load TR_M=4 weight rows at a time from DDR into a local buffer, accumulate
// exactly as tr_matmul / _matmul_hw_vpu, then quantize / apply VPU.
//
// DDR alignment requirement: ddr_W must be 16-byte aligned, and cols must be
// a multiple of 16 (true for dim=192 and ffn_dim=768).
// load_from_ddr granularity: num_words must be a multiple of 4 (16 bytes).
// TR_M=4 rows × cols bytes: 4×192=768 B = 48 words (divisible by 4 ✓).
//                           4×768=3072 B = 192 words (divisible by 4 ✓).

// Shared tile buffer — TR_M rows × max_cols bytes.  All DDR tile loads use this
// single static so only one copy lives in BSS (firmware is single-threaded).
static int8_t _ddr_tile_buf[TR_M * 768];   /* 3 072 B, max cols = ffn_dim = 768 */

// Internal: load TR_M rows starting at row `row_start` of a DDR weight matrix
// with `cols` columns into the shared tile buffer.
static void _ddr_load_tile(uint32_t ddr_W, int row_start, int cols,
                            int8_t *buf, int rm)
{
    int words = ((rm * cols) + 3) / 4;   // ceil to words
    words = (words + 3) & ~3;            // ceil to 4-word DDR granularity
    load_from_ddr((volatile unsigned int *)buf,
                  (volatile unsigned int)(ddr_W + (uint32_t)row_start * (uint32_t)cols),
                  words, 0);
}

// Scalar DDR-streaming matmul (weight rows streamed TR_M at a time).
static void _matmul_ddr_sw(uint32_t ddr_W, const int8_t *x, int8_t *y,
                           int rows, int cols, int32_t mult, int shift)
{
    int r, c, m, rm;
    for (r = 0; r < rows; r += TR_M) {
        int32_t acc[TR_M] = {0, 0, 0, 0};
        rm = (rows - r < TR_M) ? rows - r : TR_M;
        _ddr_load_tile(ddr_W, r, cols, _ddr_tile_buf, rm);
        for (c = 0; c < cols; c++) {
            int32_t xc = (int32_t)x[c];
            for (m = 0; m < rm; m++)
                acc[m] += (int32_t)_ddr_tile_buf[m * cols + c] * xc;
        }
        for (m = 0; m < rm; m++)
            y[r + m] = _quant(acc[m], mult, shift);
    }
}

// Public entry.  When TR_USE_HW_MATMUL is defined at build time (pass
// -DTR_USE_HW_MATMUL via INCDIR), the contraction is offloaded to the XBOX
// CMD=0x04 streaming sequencer; otherwise it runs the scalar core.
void tr_matmul_ddr(uint32_t ddr_W, const int8_t *x, int8_t *y,
                   int rows, int cols, int32_t mult, int shift)
{
#ifdef TR_USE_HW_MATMUL
    tr_matmul_ddr_hw(ddr_W, x, y, rows, cols, mult, shift);
#else
    _matmul_ddr_sw(ddr_W, x, y, rows, cols, mult, shift);
#endif
}

void tr_matmul_gelu_ddr(uint32_t ddr_W, const int8_t *x, int8_t *y,
                        int rows, int cols, int32_t mult, int shift)
{
#ifdef TR_USE_HW_MATMUL
    // Hardware: linear matmul (requantized to INT8) then standalone VPU GELU.
    // Equivalent to the fused path since GELU sees the same requantized INT8.
    tr_matmul_ddr_hw(ddr_W, x, y, rows, cols, mult, shift);
    tr_gelu(y, y, rows);
    return;
#else
    int r, c, m, rm;
    for (r = 0; r < rows; r += TR_M) {
        int32_t acc[TR_N] = {0, 0, 0, 0, 0, 0, 0, 0};
        int8_t  tmp[TR_N];
        rm = (rows - r < TR_M) ? rows - r : TR_M;
        _ddr_load_tile(ddr_W, r, cols, _ddr_tile_buf, rm);
        for (c = 0; c < cols; c++) {
            int32_t xc = (int32_t)x[c];
            for (m = 0; m < rm; m++)
                acc[m] += (int32_t)_ddr_tile_buf[m * cols + c] * xc;
        }
        _xlr2_vpu(acc, CMD_GELU, (uint32_t)mult, (uint32_t)shift, tmp);
        for (m = 0; m < rm; m++) y[r + m] = tmp[m];
    }
#endif
}

// Hardware streaming matmul with weights streamed from DDR (drop-in for
// tr_matmul_ddr).  Each tile-row's TR_M weight rows are loaded from DDR into the
// shared tile buffer, packed into XBOX SRAM, then the block is offloaded.
void tr_matmul_ddr_hw(uint32_t ddr_W, const int8_t *x, int8_t *y,
                      int rows, int cols, int32_t req_mult, int req_shift)
{
    if ((rows % TR_M) || (cols % TR_N) || (cols / TR_N) > MM_MAX_CTILES) {
        _matmul_ddr_sw(ddr_W, x, y, rows, cols, req_mult, req_shift);
        return;
    }
    const int CT = cols / TR_N;
    const int RT = rows / TR_M;
    int rt_block = _mm_prologue(x, CT, req_mult, req_shift);

    for (int rt0 = 0; rt0 < RT; rt0 += rt_block) {
        int nrt = (RT - rt0 < rt_block) ? RT - rt0 : rt_block;
        for (int lrt = 0; lrt < nrt; lrt++) {
            // Stream TR_M weight rows for this tile-row from DDR into the tile buf.
            _ddr_load_tile(ddr_W, (rt0 + lrt) * TR_M, cols, _ddr_tile_buf, TR_M);
            for (int ct = 0; ct < CT; ct++)
                _mm_pack_a_tile(lrt * CT + ct, _ddr_tile_buf + ct * TR_N, cols);
        }
        _mm_fire_block(nrt, CT, rt0, y);
    }
}

// ── Weight-stationary hardware matmul (multi-token) ──────────────────────────
// Computes Y[t] = W · X[t] for t in [0,n_tokens), keeping each weight row-block
// resident in XBOX SRAM and firing every token against it before moving on.
// This amortises the DDR weight read and the SRAM staging across all tokens —
// the key to a net speedup over the scalar path (per-token streaming re-reads
// the whole weight matrix n_tokens times).
//
//   X_all[t] at X_all + t*cols   (each activation vector is `cols` long)
//   Y_all[t] at Y_all + t*rows   (each output row-vector is `rows` long)
//
// Alignment: cols/rows are multiples of TR_N/TR_M in every ViT matmul and the
// buffers are 4-byte aligned, so tiles are staged with 32-bit writes.

// Stage one A-tile (TR_M×TR_N) into SRAM line `line` via 32-bit writes.
// src[m*row_stride .. +TR_N] must be 4-byte aligned (TR_N=8 → 2 words/row).
static void _mm_pack_a_tile_w(int line, const int8_t *src, int row_stride)
{
    volatile uint32_t *aw = (volatile uint32_t *)MM_A_LINE(line);
    for (int m = 0; m < TR_M; m++) {
        const uint32_t *sw = (const uint32_t *)(src + m * row_stride);
        aw[2 * m + 0] = sw[0];   // a[m][0..3]
        aw[2 * m + 1] = sw[1];   // a[m][4..7]
    }
}

// Stage B = x (CT tiles of TR_N bytes) into MEM1 via 32-bit writes.
static void _mm_stage_b_w(const int8_t *x, int CT)
{
    for (int ct = 0; ct < CT; ct++) {
        volatile uint32_t *bw = (volatile uint32_t *)MM_B_LINE(ct);
        const uint32_t *xw = (const uint32_t *)(x + ct * TR_N);
        bw[0] = xw[0];
        bw[1] = xw[1];
    }
}

void tr_matmul_ws_hw(uint32_t ddr_W, const int8_t *X_all, int8_t *Y_all,
                     int n_tokens, int rows, int cols,
                     int32_t req_mult, int req_shift)
{
    if ((rows % TR_M) || (cols % TR_N) || (cols / TR_N) > MM_MAX_CTILES) {
        for (int t = 0; t < n_tokens; t++)
            _matmul_ddr_sw(ddr_W, X_all + t * cols, Y_all + t * rows,
                           rows, cols, req_mult, req_shift);
        return;
    }
    const int CT = cols / TR_N;
    const int RT = rows / TR_M;
    int rt_block = MM_A_MAX_LINES / CT;
    if (rt_block > MM_OUT_MAX_TILES) rt_block = MM_OUT_MAX_TILES;
    if (rt_block < 1) rt_block = 1;

    *XLR2_REQ_MULT  = (uint32_t)req_mult;
    *XLR2_REQ_SHIFT = (uint32_t)req_shift;
    *XLR2_CMD       = CMD_MATMUL;

    for (int rt0 = 0; rt0 < RT; rt0 += rt_block) {
        int nrt = (RT - rt0 < rt_block) ? RT - rt0 : rt_block;

        // Stage this weight row-block from DDR into SRAM ONCE.
        for (int lrt = 0; lrt < nrt; lrt++) {
            _ddr_load_tile(ddr_W, (rt0 + lrt) * TR_M, cols, _ddr_tile_buf, TR_M);
            for (int ct = 0; ct < CT; ct++)
                _mm_pack_a_tile_w(lrt * CT + ct, _ddr_tile_buf + ct * TR_N, cols);
        }

        // Fire every token against the resident weights (only B is re-staged).
        for (int t = 0; t < n_tokens; t++) {
            _mm_stage_b_w(X_all + t * cols, CT);
            _mm_fire_block(nrt, CT, rt0, Y_all + t * rows);
        }
    }
}

// Hardware-attention tiling constants (used by _attn_av_hw and tr_vit_block_ddr).
#define ATTN_TILE     32   // query-token tile for hardware attention (bounds probs buffer)
#define ATTN_SEQ_PAD 200   // VIT_MAX_SEQ(197) padded up to a multiple of TR_N (AV cols)

// Max-normalized attention weights (precision-preserving for the AV matmul):
//   p_j = round(exp_lut[max_i(s_i) - s_j] * 127 / 2^24)  ∈ [0,127], max weight = 127.
// Unlike a sum-normalized softmax (which crushes a spread 197-way distribution
// into 0/1 INT8 values), this keeps the largest weights at full INT8 resolution;
// the ÷Σp normalisation is folded into the per-token requant multiplier instead.
// Writes p[0..n-1], zero-pads p[n..ATTN_SEQ_PAD-1], returns Σp.
static uint32_t _attn_weights(const int8_t *scr, int8_t *p, int n)
{
    int8_t vmax = scr[0];
    for (int i = 1; i < n; i++) if (scr[i] > vmax) vmax = scr[i];
    uint32_t sum = 0;
    for (int i = 0; i < n; i++) {
        uint32_t e  = _exp_lut[(uint8_t)((int)vmax - (int)scr[i])];
        uint32_t pj = (e * 127u + (1u << 23)) >> 24;   // round to [0,127]
        if (pj > 127) pj = 127;
        p[i] = (int8_t)pj;
        sum += pj;
    }
    for (int i = n; i < ATTN_SEQ_PAD; i++) p[i] = 0;
    return sum;
}

// Per-token requant multiplier that folds attention normalisation into the AV
// requant: out = quant_{attn_mult,attn_shift}(127 · acc / Σp), realised on HW as
// clamp((acc·MULT) >> 24).  MULT = round(127·attn_mult·2^24 / (Σp·2^attn_shift)).
static int32_t _attn_av_mult(uint32_t sum_p, int32_t attn_mult, int attn_shift)
{
    if (sum_p == 0) sum_p = 1;
    int64_t num = (int64_t)127 * attn_mult << 24;
    int64_t den = (int64_t)sum_p << attn_shift;
    int64_t mul = (num + den / 2) / den;
    if (mul > 0x7fffffffLL) mul = 0x7fffffffLL;   // saturate to INT32 requant reg
    return (int32_t)mul;
}

// ── Hardware attention AV (one head, tile of query tokens) ───────────────────
// out_tile[t*head_dim + d] = quant( 127·(sum_{j<seq_len} p[t][j]·V[j][d]) / Σp[t],
//                                   attn_mult, attn_shift )   via HW requant SHIFT=24.
// where V[j][d] = Vbase[j*vstride + d]  (Vbase = V_buf + hb, vstride = dim).
// Stages Vᵀ (head_dim × ATTN_SEQ_PAD, zero-padded past seq_len) into SRAM per
// weight-block; each query token fires its max-normalized weight row `p` against
// the resident Vᵀ with its own dynamic multiplier `mult_tok[t]`.
#define ATTN_AV_SHIFT 24
static void _attn_av_hw(const int8_t *Vbase, int vstride,
                        const int8_t *probs, const int32_t *mult_tok,
                        int8_t *out_tile, int tt,
                        int seq_len, int head_dim)
{
    const int CT = ATTN_SEQ_PAD / TR_N;   // contraction tiles (over keys)
    const int RT = head_dim   / TR_M;     // output row-tiles (over head_dim)
    int rt_block = MM_A_MAX_LINES / CT;
    if (rt_block > MM_OUT_MAX_TILES) rt_block = MM_OUT_MAX_TILES;
    if (rt_block < 1) rt_block = 1;

    *XLR2_REQ_SHIFT = (uint32_t)ATTN_AV_SHIFT;
    *XLR2_CMD       = CMD_MATMUL;

    for (int rt0 = 0; rt0 < RT; rt0 += rt_block) {
        int nrt = (RT - rt0 < rt_block) ? RT - rt0 : rt_block;

        // Stage Vᵀ block: A-tile line (lrt*CT+ct), byte 8*m+k = A[d][j] with
        // d = (rt0+lrt)*TR_M + m,  j = ct*TR_N + k  (transposed gather, byte-wise).
        for (int lrt = 0; lrt < nrt; lrt++) {
            for (int ct = 0; ct < CT; ct++) {
                volatile int8_t *al = MM_A_LINE(lrt * CT + ct);
                for (int mm = 0; mm < TR_M; mm++) {
                    int d = (rt0 + lrt) * TR_M + mm;
                    for (int k = 0; k < TR_N; k++) {
                        int j = ct * TR_N + k;
                        al[mm * TR_N + k] = (j < seq_len) ? Vbase[j * vstride + d] : 0;
                    }
                }
            }
        }

        // Fire each query token's weights against the resident Vᵀ block, with
        // that token's dynamic normalisation multiplier.
        for (int t = 0; t < tt; t++) {
            *XLR2_REQ_MULT = (uint32_t)mult_tok[t];
            _mm_stage_b_w(probs + t * ATTN_SEQ_PAD, CT);
            _mm_fire_block(nrt, CT, rt0, out_tile + t * head_dim);
        }
    }
}

// Self-contained inverse square root (Quake III fast-inverse-sqrt + two
// Newton-Raphson refinement steps) -- this bare-metal riscv32 toolchain does
// not link libm, so sqrtf/1.0f/sqrtf(x) is unavailable (undefined reference
// at link time). Pure float arithmetic + one bit-reinterpret, no library call.
static float _rsqrtf(float x)
{
    union { float f; uint32_t i; } conv;
    float xhalf = 0.5f * x;
    conv.f = x;
    conv.i = 0x5f3759dfu - (conv.i >> 1);
    float y = conv.f;
    y = y * (1.5f - xhalf * y * y);
    y = y * (1.5f - xhalf * y * y);
    return y;
}

// ── Software LayerNorm + bias-add ────────────────────────────────────────────
// Computed on the RISC-V core, NOT the XBOX HW sequencer -- the hardware only
// has an RMSNorm-per-8-group primitive (tr_rmsnorm, no mean-subtraction, no
// learned affine weight/bias), which was measured to collapse real-image
// classification accuracy to 0% for this checkpoint's actual weights (the
// checkpoint uses real LayerNorm at every norm point). See docs/platform/known_issues.md
// and tools/models/vit_tiny.py's _layernorm_int8/_add_bias_int8, which this
// mirrors bit-for-bit (same float math, same round-half-away-from-zero
// requantization).
//
// Mean-subtraction and variance-normalization are exactly invariant to the
// residual stream's (untracked) absolute int8 scale, so this can operate
// directly on the raw int8 values -- only the affine step (weight/bias) and
// the final requantization need an explicit float scale.
void tr_sw_layernorm(const int8_t *x, int8_t *out, int n,
                             const float *weight, const float *bias,
                             float out_scale)
{
    int i;
    float mean = 0.0f;
    for (i = 0; i < n; i++) mean += (float)x[i];
    mean /= (float)n;

    float var = 0.0f;
    for (i = 0; i < n; i++) {
        float d = (float)x[i] - mean;
        var += d * d;
    }
    var /= (float)n;

    float inv_std = _rsqrtf(var + 1e-6f);
    for (i = 0; i < n; i++) {
        float y = ((float)x[i] - mean) * inv_std * weight[i] + bias[i];
        float q = y / out_scale;
        int32_t qi = (int32_t)(q >= 0.0f ? q + 0.5f : q - 0.5f);
        if (qi > 127) qi = 127;
        if (qi < -128) qi = -128;
        out[i] = (int8_t)qi;
    }
}

// Add a float bias to an int8 tensor via dequant(scale) -> add -> requant(scale).
void tr_sw_add_bias(int8_t *y, const float *bias, int n, float scale)
{
    int i;
    for (i = 0; i < n; i++) {
        float v = (float)y[i] * scale + bias[i];
        float q = v / scale;
        int32_t qi = (int32_t)(q >= 0.0f ? q + 0.5f : q - 0.5f);
        if (qi > 127) qi = 127;
        if (qi < -128) qi = -128;
        y[i] = (int8_t)qi;
    }
}

// Load `n` float32 values (n words) from a DDR byte address into a TCDM buffer.
static inline void _ddr_read_f32(float *dst, uint32_t ddr_addr, int n)
{
    load_from_ddr((volatile unsigned int *)dst, (volatile unsigned int)ddr_addr,
                  n, 0);
}

// Same as tr_sw_add_bias, but streams the bias from DDR in chunks instead of
// requiring the caller to keep the whole (n,) float array resident in TCDM.
// Only used for W_gate's bias now (see tr_vit_block_ddr): everything else
// switched to a one-load-per-block resident buffer after this being called
// once per TOKEN (not per block) turned out to add ~30-50k extra UART DDR
// round-trips over a 12-block run -- a ~5x real-hardware slowdown for what
// was meant to be a memory-footprint optimization (docs/platform/known_issues.md).
// Chunk size is a STACK buffer (freed on return), so it doesn't compete with
// the tight static .bss budget the way a resident array would -- widened to
// cut round-trip count without that risk.
void tr_sw_add_bias_ddr(int8_t *y, uint32_t ddr_bias_addr, int n, float scale)
{
    float chunk[192];
    int done = 0;
    while (done < n) {
        int c = (n - done < 192) ? (n - done) : 192;
        load_from_ddr((volatile unsigned int *)chunk,
                      (volatile unsigned int)(ddr_bias_addr + (uint32_t)done * 4u),
                      c, 0);
        for (int i = 0; i < c; i++) {
            float v = (float)y[done + i] * scale + chunk[i];
            float q = v / scale;
            int32_t qi = (int32_t)(q >= 0.0f ? q + 0.5f : q - 0.5f);
            if (qi > 127) qi = 127;
            if (qi < -128) qi = -128;
            y[done + i] = (int8_t)qi;
        }
        done += c;
    }
}

// ── tr_vit_block_ddr ──────────────────────────────────────────────────────────
// Pre-norm ViT encoder block with all six weight matrices streamed from DDR.
//
// Memory layout (static buffers, ≤ 192 KB TCDM alongside x in caller):
//
//   K_buf[VIT_MAX_SEQ × VIT_MAX_DIM]   — K projections for all tokens (37 824 B)
//   V_buf[VIT_MAX_SEQ × VIT_MAX_DIM]   — V projections for all tokens (37 824 B)
//   X_norm[VIT_MAX_SEQ × VIT_MAX_DIM]  — pre-attn normalised activations (37 824 B)
//   K_h[VIT_MAX_SEQ × VIT_MAX_HEAD]    — K slice for one head (12 608 B)
//   V_h_T[VIT_MAX_HEAD × VIT_MAX_SEQ]  — V-transposed slice for one head (12 608 B)
//   head_out[VIT_MAX_DIM]              — one token's concat attention output (192 B)
//
//   Total static: ~138 KB.  Plus x (37 824 B) in caller → ~176 KB ≤ 192 KB ✓
//
// Weight streaming: each weight matrix is read from DDR TR_M=4 rows at a time
// inside the existing _ddr_load_tile primitive.  No full weight matrix is ever
// resident in TCDM simultaneously.
//
// W_K and W_V are each read once across all tokens (Phase 1, weight-stationary).
// W_gate and W_down are read once per token-TILE (Phase 3, weight-stationary),
// reusing the now-dead Phase-1 buffers as tile scratch so no extra TCDM is used.
// W_Q and W_O are still streamed per token (Phase 2) — see TODO there.

#define VIT_MAX_SEQ  197
#define VIT_MAX_DIM  192
#define VIT_MAX_HEAD  64   // max head_dim = dim / n_heads = 192/3

// Phase-3 FFN token tile.  ffn_h[T*ffn_dim] must fit the reused K_buf
// (VIT_MAX_SEQ*VIT_MAX_DIM = 37 824 B); 48*768 = 36 864 B ≤ that.  T=48 → the
// FFN weights are read ceil(197/48)=5x per block instead of 197x.
#define VIT_FFN_TOKEN_TILE  48

void tr_vit_block_ddr(int8_t *x,
                      uint32_t ddr_W_Q, uint32_t ddr_W_K, uint32_t ddr_W_V,
                      uint32_t ddr_W_O, uint32_t ddr_W_gate, uint32_t ddr_W_down,
                      const TrVitBlockCfg *cfg)
{
    static int8_t K_buf  [VIT_MAX_SEQ * VIT_MAX_DIM];
    static int8_t V_buf  [VIT_MAX_SEQ * VIT_MAX_DIM];
    static int8_t X_norm [VIT_MAX_SEQ * VIT_MAX_DIM];
#ifdef TR_USE_HW_MATMUL
    // Hardware attention scratch (token-tiled).  Replaces the K_h/V_h_T copies —
    // smaller, and scores read K_buf/V_buf directly by stride.
    static int8_t probs_tile   [ATTN_TILE * ATTN_SEQ_PAD];   // 6.4 KB
    static int8_t attn_out_tile[ATTN_TILE * VIT_MAX_HEAD];   // 2 KB
    static int8_t head_out_tile[ATTN_TILE * VIT_MAX_DIM];    // 6.1 KB
    // Q-proj output (all heads, weight-stationary), then reused for O-proj
    // output once the per-head loop is done with it (never live at once).
    static int8_t qo_tile      [ATTN_TILE * VIT_MAX_DIM];    // 6.1 KB
#else
    static int8_t K_h    [VIT_MAX_SEQ * VIT_MAX_HEAD];
    static int8_t V_h_T  [VIT_MAX_HEAD * VIT_MAX_SEQ];
    static int8_t head_out[VIT_MAX_DIM];
#endif
    // Software LayerNorm affine params: norm1 (Phase 1) and norm2 (Phase 3)
    // never need to be resident at the same time, so they share one pair of
    // buffers, reloaded at the top of Phase 3 (see below).
    static float norm_w[VIT_MAX_DIM], norm_b[VIT_MAX_DIM];
    // Linear-layer biases: K+V (Phase 1), then Q+O (Phase 2), then just down
    // (Phase 3) -- none of those three pairs is needed at the same time as
    // another, so they share one pair of buffers too, loaded ONCE per block
    // (not per-token/per-tile -- an earlier version streamed each bias fresh
    // from DDR on every use to save TCDM, which technically fit but was
    // ruinously slow: K/V alone re-fetched the same 768 B ~28,000 times over
    // a 12-block run via UART, turning a ~100s inference into ~530s on real
    // hardware; see docs/platform/known_issues.md). W_gate's bias is the one exception
    // still streamed per-tile (tr_sw_add_bias_ddr) since it's only called a
    // handful of times per block (once per FFN token-tile, not per-token) and
    // keeping its full 768-float array resident isn't worth the TCDM cost.
    static float bias_a[VIT_MAX_DIM], bias_b[VIT_MAX_DIM];

    const int seq_len  = cfg->seq_len;
    const int dim      = cfg->dim;
    const int n_heads  = cfg->n_heads;
    const int ffn_dim  = cfg->ffn_dim;
    const int head_dim = dim / n_heads;
    int s, h, d, r, c, m, rm;

    _ddr_read_f32(norm_w, cfg->ddr_norm1_w, dim);
    _ddr_read_f32(norm_b, cfg->ddr_norm1_b, dim);

    uint32_t ph_p1 = 0, ph_qproj = 0, ph_kvbuild = 0,
             ph_attn = 0, ph_oproj = 0, ph_p3 = 0, _t0;
    (void)_t0; (void)ph_p1; (void)ph_qproj; (void)ph_kvbuild;
    (void)ph_attn; (void)ph_oproj; (void)ph_p3;
    _t0 = PH_NOW();

#ifdef TR_DEEP_DEBUG
    // Only dump block 0 -- later blocks would just add noise at this stage.
    static int _dbg_block_idx = 0;
    int _dbg_active = (_dbg_block_idx == 0);
    _dbg_block_idx++;
    if (_dbg_active)
        bm_printf("[DEEPDBG] === block 0, token %d, dim=%d ===\n", TR_DEBUG_TOKEN, dim);
#endif

    // ── Phase 1: pre-attention LayerNorm (software) → X_norm; compute K, V for
    // all tokens, then add their biases (software).
    // W_K and W_V each read once across all tokens: outer loop is weight row-tile,
    // inner loop is tokens.  This avoids seq_len DDR reads per weight matrix.
    {
        // Compute X_norm[s] = LayerNorm(x[s]) for all tokens
        for (s = 0; s < seq_len; s++)
            tr_sw_layernorm(x + s * dim, X_norm + s * dim, dim,
                             norm_w, norm_b, cfg->ln1_scale);

        // K/V biases, loaded once for the whole block (not per-token).
        _ddr_read_f32(bias_a, cfg->ddr_b_K, dim);
        _ddr_read_f32(bias_b, cfg->ddr_b_V, dim);

#ifdef TR_DEEP_DEBUG
        if (_dbg_active) {
            _dbg_dump("x_in[token]  (pre-LayerNorm)", x + TR_DEBUG_TOKEN * dim, dim);
            _dbg_dump("X_norm[token] (post-LayerNorm)", X_norm + TR_DEBUG_TOKEN * dim, dim);
        }
#endif

#ifdef TR_VIT_DEBUG
        bm_printf("[TRDBG] x[0][:4]=%d %d %d %d  X_norm[0][:4]=%d %d %d %d\n",
                  (int)x[0],(int)x[1],(int)x[2],(int)x[3],
                  (int)X_norm[0],(int)X_norm[1],(int)X_norm[2],(int)X_norm[3]);
#endif

#ifdef TR_USE_HW_MATMUL
        // Hardware, weight-stationary: each W_K / W_V row-block is staged into
        // SRAM once and fired against all seq_len tokens (X_norm), so the weight
        // matrix is read from DDR once — not once per token.
        (void)r; (void)c; (void)m; (void)rm;
        tr_matmul_ws_hw(ddr_W_K, X_norm, K_buf, seq_len, dim, dim,
                        cfg->proj_mult, cfg->proj_shift);
        tr_matmul_ws_hw(ddr_W_V, X_norm, V_buf, seq_len, dim, dim,
                        cfg->proj_mult, cfg->proj_shift);
        for (s = 0; s < seq_len; s++) {
            tr_sw_add_bias(K_buf + s * dim, bias_a, dim, cfg->proj_scale);
            tr_sw_add_bias(V_buf + s * dim, bias_b, dim, cfg->proj_scale);
        }
#else
        // K[s] = matmul(W_K, X_norm[s])  — stream W_K once for all s
        for (r = 0; r < dim; r += TR_M) {
            rm = (dim - r < TR_M) ? dim - r : TR_M;
            _ddr_load_tile(ddr_W_K, r, dim, _ddr_tile_buf, rm);
            for (s = 0; s < seq_len; s++) {
                int32_t acc[TR_M] = {0, 0, 0, 0};
                for (c = 0; c < dim; c++) {
                    int32_t xc = (int32_t)X_norm[s * dim + c];
                    for (m = 0; m < rm; m++)
                        acc[m] += (int32_t)_ddr_tile_buf[m * dim + c] * xc;
                }
                for (m = 0; m < rm; m++)
                    K_buf[s * dim + r + m] = _quant(acc[m], cfg->proj_mult, cfg->proj_shift);
            }
        }

        // V[s] = matmul(W_V, X_norm[s])  — stream W_V once for all s
        for (r = 0; r < dim; r += TR_M) {
            rm = (dim - r < TR_M) ? dim - r : TR_M;
            _ddr_load_tile(ddr_W_V, r, dim, _ddr_tile_buf, rm);
            for (s = 0; s < seq_len; s++) {
                int32_t acc[TR_M] = {0, 0, 0, 0};
                for (c = 0; c < dim; c++) {
                    int32_t xc = (int32_t)X_norm[s * dim + c];
                    for (m = 0; m < rm; m++)
                        acc[m] += (int32_t)_ddr_tile_buf[m * dim + c] * xc;
                }
                for (m = 0; m < rm; m++)
                    V_buf[s * dim + r + m] = _quant(acc[m], cfg->proj_mult, cfg->proj_shift);
            }
        }
        for (s = 0; s < seq_len; s++) {
            tr_sw_add_bias(K_buf + s * dim, bias_a, dim, cfg->proj_scale);
            tr_sw_add_bias(V_buf + s * dim, bias_b, dim, cfg->proj_scale);
        }
#endif // TR_USE_HW_MATMUL
    }
    PH_ACC(ph_p1, _t0);

#ifdef TR_DEEP_DEBUG
    if (_dbg_active) {
        _dbg_dump("K_buf[token] (post K-proj)", K_buf + TR_DEBUG_TOKEN * dim, dim);
        _dbg_dump("V_buf[token] (post V-proj)", V_buf + TR_DEBUG_TOKEN * dim, dim);
    }
#endif

    // ── Phase 2: Q projections + attention + output projection. ──────────────
    // Q/O biases, loaded once for the whole block (not per-token/per-tile) --
    // same rationale as K/V above. norm_w/norm_b (Phase 1's norm1) are dead
    // from here until Phase 3 reloads them as norm2, so this doesn't grow the
    // block's peak TCDM footprint.
    _ddr_read_f32(bias_a, cfg->ddr_b_Q, dim);
    _ddr_read_f32(bias_b, cfg->ddr_b_O, dim);
#ifdef TR_USE_HW_MATMUL
    // Hardware attention, token-tiled.  Q-proj and O-proj are weight-stationary
    // (one DDR stream of the whole tile, like K/V-proj in Phase 1) → scores
    // (CPU dot on K_buf) → row softmax (CPU) → value-projection AV on the
    // MAC array (Vᵀ weight-stationary per tile).  Removes the int64 flash inner
    // loop and the K_h/V_h_T copies.  softmax_row → AV matches tr_flash_attn_query
    // within ±1 LSB.
    for (int t0 = 0; t0 < seq_len; t0 += ATTN_TILE) {
        int tt = (seq_len - t0 < ATTN_TILE) ? seq_len - t0 : ATTN_TILE;

        // Q-proj, weight-stationary: streams W_Q from DDR ONCE for the whole
        // tile (all tt tokens, all heads at once via dim=192), instead of the
        // old tt-per-head-per-tile re-streams of the same weight slice. Was
        // the single biggest hotspot (~31% of block time).
        _t0 = PH_NOW();
        tr_matmul_ws_hw(ddr_W_Q, X_norm + t0 * dim, qo_tile, tt, dim, dim,
                        cfg->proj_mult, cfg->proj_shift);
        for (int tk = 0; tk < tt; tk++)
            tr_sw_add_bias(qo_tile + tk * dim, bias_a, dim, cfg->proj_scale);
        PH_ACC(ph_qproj, _t0);

#ifdef TR_DEEP_DEBUG
        if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
            _dbg_dump("Q_all_heads[token] (post Q-proj, HW weight-stationary)",
                      qo_tile + (TR_DEBUG_TOKEN - t0) * dim, dim);
#endif

        for (h = 0; h < n_heads; h++) {
            int hb = h * head_dim;
            int32_t mult_tile[ATTN_TILE];   // per-token AV normalisation multipliers

            for (int tk = 0; tk < tt; tk++) {
                const int8_t *Q_h_s = qo_tile + tk * dim + hb;
                int8_t  scr  [VIT_MAX_SEQ];
                int8_t *prow = probs_tile + tk * ATTN_SEQ_PAD;

                // scores (CPU) → max-normalized weights + per-token AV multiplier
                _t0 = PH_NOW();
                for (int j = 0; j < seq_len; j++) {
                    const int8_t *kj = K_buf + j * dim + hb;
                    int32_t acc = 0;
                    for (d = 0; d < head_dim; d++)
                        acc += (int32_t)kj[d] * (int32_t)Q_h_s[d];
                    scr[j] = _quant(acc, cfg->score_mult, cfg->score_shift);
                }
                uint32_t sump = _attn_weights(scr, prow, seq_len);
                mult_tile[tk] = _attn_av_mult(sump, cfg->attn_mult, cfg->attn_shift);
                PH_ACC(ph_attn, _t0);
            }

            // AV on the MAC array (Vᵀ weight-stationary, per-token dynamic mult).
            _t0 = PH_NOW();
            _attn_av_hw(V_buf + hb, dim, probs_tile, mult_tile, attn_out_tile, tt,
                        seq_len, head_dim);
            PH_ACC(ph_attn, _t0);

#ifdef TR_ATTN_DEBUG
            // Compare hardware AV vs a software recompute (same probs, V, mult):
            // isolates a hardware-fire bug (hw!=sw) from an algorithm bug (hw==sw).
            if (t0 == 0 && h == 0) {
                for (int dd = 0; dd < 4; dd++) {
                    int32_t acc = 0;
                    for (int j = 0; j < seq_len; j++)
                        acc += (int32_t)probs_tile[j] * (int32_t)V_buf[j * dim + hb + dd];
                    int64_t sw = ((int64_t)acc * mult_tile[0] + (1LL << (ATTN_AV_SHIFT - 1)))
                                     >> ATTN_AV_SHIFT;
                    if (sw > 127) sw = 127; if (sw < -128) sw = -128;
                    bm_printf("[ATTNDBG] d%d hw=%d sw=%d  acc=%d mult=%d\n",
                              dd, (int)attn_out_tile[dd], (int)sw, (int)acc, (int)mult_tile[0]);
                }
            }
#endif

            for (int tk = 0; tk < tt; tk++)
                for (d = 0; d < head_dim; d++)
                    head_out_tile[tk * dim + hb + d] = attn_out_tile[tk * head_dim + d];
        }

#ifdef TR_DEEP_DEBUG
        if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
            _dbg_dump("head_out_tile[token] (post attention, all heads, HW)",
                      head_out_tile + (TR_DEBUG_TOKEN - t0) * dim, dim);
#endif

        // Output projection, weight-stationary: same trick as Q-proj above --
        // one DDR stream of W_O for the whole tile instead of tt per-token
        // streams (was the #2 hotspot, ~31% of block time). qo_tile is safe
        // to reuse here: the per-head loop above is done reading it.
        _t0 = PH_NOW();
        tr_matmul_ws_hw(ddr_W_O, head_out_tile, qo_tile, tt, dim, dim,
                        cfg->oproj_mult, cfg->oproj_shift);
        for (int tk = 0; tk < tt; tk++)
            tr_sw_add_bias(qo_tile + tk * dim, bias_b, dim, cfg->oproj_scale);
        PH_ACC(ph_oproj, _t0);

#ifdef TR_DEEP_DEBUG
        if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
            _dbg_dump("oproj_out[token] (post O-proj, HW, pre-residual)",
                      qo_tile + (TR_DEBUG_TOKEN - t0) * dim, dim);
#endif

        for (int tk = 0; tk < tt; tk++) {
            tr_add(x + (t0 + tk) * dim, qo_tile + tk * dim, dim);
#ifdef TR_DEEP_DEBUG
            if (_dbg_active && t0 + tk == TR_DEBUG_TOKEN)
                _dbg_dump("x_immediate[token] (right after THIS token's tr_add)",
                          x + TR_DEBUG_TOKEN * dim, dim);
#endif
        }

#ifdef TR_DEEP_DEBUG
        if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
            _dbg_dump("x[token] (post O-proj+residual, pre-FFN, HW)",
                      x + TR_DEBUG_TOKEN * dim, dim);
#endif
    }
#else
    // Scalar / per-token: flash attention on the CPU, K_h/V_h_T slice copies.
    for (s = 0; s < seq_len; s++) {
        const int8_t *xn = X_norm + s * dim;

        for (d = 0; d < dim; d++) head_out[d] = 0;

        for (h = 0; h < n_heads; h++) {
            int hb = h * head_dim;
            int8_t Q_h_s[VIT_MAX_HEAD];
            int8_t out_h [VIT_MAX_HEAD];

            tr_matmul_ddr(ddr_W_Q + (uint32_t)hb * (uint32_t)dim,
                          xn, Q_h_s,
                          head_dim, dim,
                          cfg->proj_mult, cfg->proj_shift);
            tr_sw_add_bias(Q_h_s, bias_a + hb, head_dim, cfg->proj_scale);

#ifdef TR_DEEP_DEBUG
            if (_dbg_active && s == TR_DEBUG_TOKEN && h == 0)
                _dbg_dump("Q_h_s[token] head0 (post Q-proj)", Q_h_s, head_dim);
#endif

            for (int t = 0; t < seq_len; t++)
                for (d = 0; d < head_dim; d++) {
                    K_h  [t * head_dim + d]    = K_buf[t * dim + hb + d];
                    V_h_T[d * seq_len  + t]    = V_buf[t * dim + hb + d];
                }

            tr_flash_attn_query(Q_h_s, K_h, V_h_T, out_h,
                                seq_len, head_dim,
                                cfg->score_mult, cfg->score_shift,
                                cfg->attn_mult,  cfg->attn_shift);

            for (d = 0; d < head_dim; d++)
                head_out[hb + d] = out_h[d];
        }

#ifdef TR_DEEP_DEBUG
        if (_dbg_active && s == TR_DEBUG_TOKEN)
            _dbg_dump("head_out[token] (post attention, all heads)", head_out, dim);
#endif

        {
            int8_t proj[VIT_MAX_DIM];
            tr_matmul_ddr(ddr_W_O, head_out, proj, dim, dim,
                          cfg->oproj_mult, cfg->oproj_shift);
            tr_sw_add_bias(proj, bias_b, dim, cfg->oproj_scale);
            tr_add(x + s * dim, proj, dim);
        }

#ifdef TR_DEEP_DEBUG
        if (_dbg_active && s == TR_DEBUG_TOKEN)
            _dbg_dump("x[token] (post O-proj+residual, pre-FFN)", x + s * dim, dim);
#endif
    }
#endif // TR_USE_HW_MATMUL

    _t0 = PH_NOW();

    // ── Phase 3: pre-FFN RMSNorm + FFN, token-tiled weight-stationary. ──────
    // Stream W_gate / W_down once per token-tile (was once per token), cutting
    // FFN DDR traffic ~seq_len/T×.  The Phase-1 buffers are dead here, so reuse
    // them as tile scratch (no extra TCDM):
    //   xn_tile      = X_norm : T × dim       pre-FFN normalised activations
    //   ffn_h        = K_buf  : T × ffn_dim   gate output (GELU)
    //   ffn_out_tile = V_buf  : T × dim       down output, added to residual
    // The per-element math (accumulation order, GELU, quant) is identical to the
    // old per-token path, so the result is bit-for-bit unchanged.
    {
        // norm_w/norm_b currently hold norm1 (Phase 1 is done with them) --
        // reload as norm2 for this phase's LayerNorm (see the shared-buffer
        // note where norm_w/norm_b are declared).
        _ddr_read_f32(norm_w, cfg->ddr_norm2_w, dim);
        _ddr_read_f32(norm_b, cfg->ddr_norm2_b, dim);
        // Same for bias_a: Phase 2's b_Q is dead, reload as down's bias
        // (loaded once for the whole block instead of once per token).
        _ddr_read_f32(bias_a, cfg->ddr_b_down, dim);
#ifdef TR_USE_HW_MATMUL
        // Hardware, weight-stationary, token-tiled (T = VIT_FFN_TOKEN_TILE):
        // stage each W_gate / W_down row-block into SRAM once and fire all T
        // tokens against it, so the FFN weights are read from DDR ~seq/T× per
        // block instead of once per token.  ffn_h must fit the reused K_buf, so
        // the sequence is tiled exactly like the scalar path.
        // Gate = matmul(HW, gate scale) + tr_gelu(HW VPU) — the fused requant
        // point, so results match the scalar branch.
        int8_t *xn_tile = X_norm;   // T × dim
        int8_t *ffn_h   = K_buf;    // T × ffn_dim
        int8_t *ffn_out = V_buf;    // T × dim
        int t0, tt, tk;
        for (t0 = 0; t0 < seq_len; t0 += VIT_FFN_TOKEN_TILE) {
            tt = (seq_len - t0 < VIT_FFN_TOKEN_TILE) ? seq_len - t0 : VIT_FFN_TOKEN_TILE;
            for (tk = 0; tk < tt; tk++)
                tr_sw_layernorm(x + (t0 + tk) * dim, xn_tile + tk * dim, dim,
                                 norm_w, norm_b, cfg->ln2_scale);
#ifdef TR_DEEP_DEBUG
            if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
                _dbg_dump("xn_pre_ffn[token] (post pre-FFN LayerNorm, HW)",
                          xn_tile + (TR_DEBUG_TOKEN - t0) * dim, dim);
#endif
            tr_matmul_ws_hw(ddr_W_gate, xn_tile, ffn_h, tt, ffn_dim, dim,
                            cfg->ffn_gate_mult, cfg->ffn_gate_shift);
            for (tk = 0; tk < tt; tk++) {
                tr_sw_add_bias_ddr(ffn_h + tk * ffn_dim, cfg->ddr_b_gate, ffn_dim, cfg->ffn_gate_scale);
                tr_gelu(ffn_h + tk * ffn_dim, ffn_h + tk * ffn_dim, ffn_dim);
            }
#ifdef TR_DEEP_DEBUG
            if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
                _dbg_dump("ffn_h[token] (post gate GELU, HW)",
                          ffn_h + (TR_DEBUG_TOKEN - t0) * ffn_dim, ffn_dim);
#endif
            tr_matmul_ws_hw(ddr_W_down, ffn_h, ffn_out, tt, dim, ffn_dim,
                            cfg->ffn_down_mult, cfg->ffn_down_shift);
            for (tk = 0; tk < tt; tk++)
                tr_sw_add_bias(ffn_out + tk * dim, bias_a, dim, cfg->ffn_down_scale);
#ifdef TR_DEEP_DEBUG
            if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
                _dbg_dump("ffn_out[token] (post down-proj, HW, pre-residual)",
                          ffn_out + (TR_DEBUG_TOKEN - t0) * dim, dim);
#endif
            for (tk = 0; tk < tt; tk++)
                tr_add(x + (t0 + tk) * dim, ffn_out + tk * dim, dim);
        }
#else
        int8_t *xn_tile      = X_norm;
        int8_t *ffn_h        = K_buf;
        int8_t *ffn_out_tile = V_buf;
        int t0, tt, tk;

        for (t0 = 0; t0 < seq_len; t0 += VIT_FFN_TOKEN_TILE) {
            tt = (seq_len - t0 < VIT_FFN_TOKEN_TILE) ? seq_len - t0 : VIT_FFN_TOKEN_TILE;

            // Pre-FFN LayerNorm (software) for the tile
            for (tk = 0; tk < tt; tk++)
                tr_sw_layernorm(x + (t0 + tk) * dim, xn_tile + tk * dim, dim,
                                 norm_w, norm_b, cfg->ln2_scale);

#ifdef TR_DEEP_DEBUG
            if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
                _dbg_dump("xn_pre_ffn[token] (post pre-FFN LayerNorm)",
                          xn_tile + (TR_DEBUG_TOKEN - t0) * dim, dim);
#endif

            // Gate (pre-GELU): ffn_h[tk][r] = W_gate[r] . xn_tile[tk] — stream
            // W_gate once. Requantized to int8 (NOT fused with GELU) so the
            // bias can be added before the nonlinearity, matching the linear-
            // layer-then-activation order; GELU applied in a separate pass
            // below once each token's full row is assembled.
            for (r = 0; r < ffn_dim; r += TR_M) {
                rm = (ffn_dim - r < TR_M) ? ffn_dim - r : TR_M;
                _ddr_load_tile(ddr_W_gate, r, dim, _ddr_tile_buf, rm);
                for (tk = 0; tk < tt; tk++) {
                    int32_t acc[TR_M] = {0, 0, 0, 0};
                    const int8_t *xn = xn_tile + tk * dim;
                    for (c = 0; c < dim; c++) {
                        int32_t xc = (int32_t)xn[c];
                        for (m = 0; m < rm; m++)
                            acc[m] += (int32_t)_ddr_tile_buf[m * dim + c] * xc;
                    }
                    for (m = 0; m < rm; m++)
                        ffn_h[tk * ffn_dim + r + m] =
                            _quant(acc[m], cfg->ffn_gate_mult, cfg->ffn_gate_shift);
                }
            }
            for (tk = 0; tk < tt; tk++) {
                tr_sw_add_bias_ddr(ffn_h + tk * ffn_dim, cfg->ddr_b_gate, ffn_dim, cfg->ffn_gate_scale);
                tr_gelu(ffn_h + tk * ffn_dim, ffn_h + tk * ffn_dim, ffn_dim);
            }

#ifdef TR_DEEP_DEBUG
            if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
                _dbg_dump("ffn_h[token] (post gate GELU)",
                          ffn_h + (TR_DEBUG_TOKEN - t0) * ffn_dim, ffn_dim);
#endif

            // Down: ffn_out[tk][r] = W_down[r] . ffn_h[tk] — stream W_down once
            for (r = 0; r < dim; r += TR_M) {
                rm = (dim - r < TR_M) ? dim - r : TR_M;
                _ddr_load_tile(ddr_W_down, r, ffn_dim, _ddr_tile_buf, rm);
                for (tk = 0; tk < tt; tk++) {
                    int32_t acc[TR_M] = {0, 0, 0, 0};
                    const int8_t *hh = ffn_h + tk * ffn_dim;
                    for (c = 0; c < ffn_dim; c++) {
                        int32_t hc = (int32_t)hh[c];
                        for (m = 0; m < rm; m++)
                            acc[m] += (int32_t)_ddr_tile_buf[m * ffn_dim + c] * hc;
                    }
                    for (m = 0; m < rm; m++)
                        ffn_out_tile[tk * dim + r + m] =
                            _quant(acc[m], cfg->ffn_down_mult, cfg->ffn_down_shift);
                }
            }
            for (tk = 0; tk < tt; tk++)
                tr_sw_add_bias(ffn_out_tile + tk * dim, bias_a, dim, cfg->ffn_down_scale);

#ifdef TR_DEEP_DEBUG
            if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
                _dbg_dump("ffn_out[token] (post down-proj, pre-residual)",
                          ffn_out_tile + (TR_DEBUG_TOKEN - t0) * dim, dim);
#endif

            // Residual add
            for (tk = 0; tk < tt; tk++)
                tr_add(x + (t0 + tk) * dim, ffn_out_tile + tk * dim, dim);

#ifdef TR_DEEP_DEBUG
            if (_dbg_active && t0 <= TR_DEBUG_TOKEN && TR_DEBUG_TOKEN < t0 + tt)
                _dbg_dump("x_out_immediate[token] (right after residual add, same tile)",
                          x + TR_DEBUG_TOKEN * dim, dim);
#endif

#ifdef TR_VIT_DEBUG
            if (t0 == 0)
                bm_printf("[TRDBG] tok0 ffn_h[:4]=%d %d %d %d  ffn_out[:4]=%d %d %d %d\n",
                          (int)ffn_h[0],(int)ffn_h[1],(int)ffn_h[2],(int)ffn_h[3],
                          (int)ffn_out_tile[0],(int)ffn_out_tile[1],
                          (int)ffn_out_tile[2],(int)ffn_out_tile[3]);
#endif
        }
#endif // TR_USE_HW_MATMUL
    }
    PH_ACC(ph_p3, _t0);

#ifdef TR_DEEP_DEBUG
    if (_dbg_active) {
        _dbg_dump("x_out[token] (post block: attn+oproj+ffn)",
                  x + TR_DEBUG_TOKEN * dim, dim);
        bm_printf("[DEEPDBG] === stopping after block 0 ===\n");
    }
#endif

#ifdef TR_PROFILE_PHASES
    // Per-block breakdown (cycles).  attn = CPU flash attention; kvbuild = the
    // per-head K/V slice copies; the rest are the projection / FFN matmuls.
    bm_printf("  [PH] p1=%d qproj=%d kvbuild=%d attn=%d oproj=%d p3=%d cyc\n",
              (int)ph_p1, (int)ph_qproj, (int)ph_kvbuild,
              (int)ph_attn, (int)ph_oproj, (int)ph_p3);
#endif
}

// ── tr_flash_attn_query ───────────────────────────────────────────────────────
// Online softmax attention for a single query vector.
// Running state (all Q24 fixed-point):
//   m   : INT8 running max of scores
//   l   : uint64 Q24 sum of exp(score_j - m)
//   o[] : int64  Q24*INT8 accumulator = sum_j(exp_j * V_T[:,j])
// When a new max is found, l and o are rescaled by exp(m_old - m_new) before
// updating m, so the Q24 values remain in a consistent normalisation frame.
// Final: out[d] = _quant(round(o[d]*127/l), attn_mult, attn_shift)
void tr_flash_attn_query(const int8_t *Q_vec,
                          const int8_t *K,
                          const int8_t *V_T,
                          int8_t *out,
                          int seq_len, int head_dim,
                          int32_t score_mult, int score_shift,
                          int32_t attn_mult,  int attn_shift)
{
    int j, d;
    int8_t   m     = -128;
    int      first = 1;
    uint64_t l     = 0;
    int64_t  o[TR_MAX_HEAD_DIM];

    for (d = 0; d < head_dim; d++) o[d] = 0;

    for (j = 0; j < seq_len; j++) {
        int32_t acc_j = 0;
        for (d = 0; d < head_dim; d++)
            acc_j += (int32_t)K[j * head_dim + d] * (int32_t)Q_vec[d];
        int8_t s_j = _quant(acc_j, score_mult, score_shift);

        uint32_t e_j;
        if (first) {
            m     = s_j;
            first = 0;
            e_j   = _exp_lut[0];
        } else if ((int)s_j > (int)m) {
            uint8_t  delta = (uint8_t)((int)s_j - (int)m);
            uint32_t scale = _exp_lut[delta];
            l = ((uint64_t)l * (uint64_t)scale + (1u << 23)) >> 24;
            for (d = 0; d < head_dim; d++)
                o[d] = (o[d] * (int64_t)scale + (1LL << 23)) >> 24;
            m   = s_j;
            e_j = _exp_lut[0];
        } else {
            uint8_t delta = (uint8_t)((int)m - (int)s_j);
            e_j = _exp_lut[delta];
        }

        l += (uint64_t)e_j;
        for (d = 0; d < head_dim; d++)
            o[d] += (int64_t)e_j * (int32_t)V_T[d * seq_len + j];
    }

    if (l == 0) {
        for (d = 0; d < head_dim; d++) out[d] = 0;
        return;
    }

    for (d = 0; d < head_dim; d++) {
        // round(o[d] * 127 / l), then requantise.
        // l is always positive; use signed division with half-up rounding.
        int64_t num = o[d] * 127LL + (int64_t)(l / 2u);
        int32_t acc = (int32_t)(num / (int64_t)l);
        out[d] = _quant(acc, attn_mult, attn_shift);
    }
}