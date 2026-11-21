#include "tr_tensor.h"
#include "tr_attn_int.h"
#include <ddr_lib.h>
#include <bm_printf.h>

// ── XBOX hardware addresses ───────────────────────────────────────────────────
// XLR2 (xbox_xlr_trsoc) SRAM layout:
//   MEM0 line 4  : a_mat[4][8]   INT8, row-major (32 bytes)
//   MEM0 line 5  : b_vec[8]      INT8 (bytes 0-7) | c_vec[4] INT32 (bytes 8-23)
//   MEM0 line 6  : ext_sram_b[8] INT8 (bytes 0-7)
//   MEM1 line 4  : vpu_data_out[8]: INT8 bytes (softmax), or sign-extended int16 halfwords for the 12-bit RMSNorm / SwiGLU codes (CMD 0x0A, 0x0C)
//   MEM1 line 5  : word 0 write → trigger | word 7 read → done
// host_regs (APB 0x1A400000):
//   reg 0 = CMD (see docs/llama/hardware-spec.md)
//   reg 2 = REQ_MULT, reg 3 = REQ_SHIFT

#ifdef TR_HOST_MODEL
// Host build: the XBOX registers and SRAM are a software model (host/tr_host_model.cpp, golden models of the RTL);
// it defines _TCM, XLR2_REG and XLR2_FIRE so that this file is compiled unchanged.
#include "tr_host_model.h"
#else
#define XBOX_TCM_BASE  0x00200000u
#define XBOX_APB_BASE  0x1A400000u

#define _TCM(mem, line, word) \
    (XBOX_TCM_BASE + (unsigned)(mem)*1024*32 + (unsigned)(line)*32 + (unsigned)(word)*4)
#define XLR2_REG(n) ((volatile uint32_t*)(XBOX_APB_BASE + (unsigned)(n)*4))
#define XLR2_FIRE() (*((volatile uint32_t*) _TCM(1, 5, 0)) = 1)      // write to MEM1 line 5 word 0 triggers the command
#endif

#define XLR2_AMAT   ((volatile int8_t  *) _TCM(0, 4, 0))
#define XLR2_BVEC   ((volatile int8_t  *) _TCM(0, 5, 0))
#define XLR2_CVEC   ((volatile int32_t *) _TCM(0, 5, 2))
#define XLR2_SRAMB  ((volatile int8_t  *) _TCM(0, 6, 0))
#define XLR2_RESULT ((volatile int8_t  *) _TCM(1, 4, 0))
#define XLR2_RESULT16 ((volatile int16_t *) _TCM(1, 4, 0))   // 12-bit codes: lane i at halfword i (little endian)
#define XLR2_TRIG   ((volatile uint32_t*) _TCM(1, 5, 0))
#define XLR2_DONE   ((volatile uint32_t*) _TCM(1, 5, 7))

#define XLR2_CMD       XLR2_REG(0)
#define XLR2_REQ_MULT  XLR2_REG(2)
#define XLR2_REQ_SHIFT XLR2_REG(3)

#define CMD_MATMUL   0x04u

// Llama operators (host-sequenced over 8-lane tiles; see docs/llama/hardware-spec.md)
#define CMD_RMS_SUM_FIRST  0x07u   // RMSNorm sum of squares, first tile (clears the accumulator)
#define CMD_RMS_SUM_NEXT   0x08u   // RMSNorm sum of squares, next tile
#define CMD_RMS_SCALE      0x09u   // RMSNorm scale: mean, ln, exp -> inv_rms register (once per row)
#define CMD_RMS_APPLY      0x0Au   // RMSNorm apply, one tile
#define XLR2_RMS_LOG2N     XLR2_REG(6)   // log2(RMSNorm row length)
#define CMD_SW_SILU        0x05u   // SwiGLU silu group (gate) into the controller's scratch_a
#define CMD_SW_MAX         0x06u   // SwiGLU running max of |silu * up| (up)
#define CMD_SW_APPLY       0x0Cu   // SwiGLU apply (up): 8 outputs
#define CMD_SW_GAIN        0x0Bu   // SwiGLU row gain e (once per row)
#define CMD_SM_TILE        0x01u   // softmax tile: 8 probabilities (Q0.8) and z
#define XLR2_GAIN_WORD     ((volatile int32_t *) _TCM(1, 4, 2))   // gain e, written after 0x0B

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
#define XLR2_MM_RAW    XLR2_REG(7)   // 1: results are raw int32 accumulators (two row-tiles per SRAM line)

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

#ifdef TR_PROFILE
volatile TrProf tr_prof;
void tr_prof_reset(void) { volatile uint32_t *p = (volatile uint32_t *)&tr_prof; for (volatile unsigned i = 0; i < sizeof(TrProf) / 4; i++) p[i] = 0; }   // volatile counter: see tr_lprof_reset
#endif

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

    XLR2_FIRE();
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

// ── Raw-accumulator matmul: int32 results, contraction split into chunks ─────
// The SRAM holds at most MM_MAX_CTILES activation tiles, so long contractions run as several fires whose exact int32 partial
// sums the CPU adds (the requantizer is bypassed in raw mode, nothing saturates or rounds).
static void _mm_fire_block_raw(int nrt, int CT, int rt0, int32_t *acc, int first_chunk)
{
    TR_PT(t0);
    *XLR2_MM_ROWS   = (uint32_t)nrt;
    *XLR2_MM_CTILES = (uint32_t)CT;
    *XLR2_DONE = 0;
    { volatile uint32_t g = 0; while (*XLR2_DONE) { if (++g >= 2000000u) break; } }
    XLR2_FIRE();
    { volatile uint32_t to = 0;
      while (!*XLR2_DONE) { if (++to >= 2000000u) { tr_mm_timeout_count++; break; } } }
    TR_PA(mm_wait, t0); TR_PN(mm_fires, 1); TR_PN(mm_tiles, nrt * CT);
    TR_PT(t1);

    for (int lrt = 0; lrt < nrt; lrt++) {
        volatile int32_t *ol = (volatile int32_t *)MM_OUT_LINE(lrt >> 1) + ((lrt & 1) << 2);
        for (int m = 0; m < TR_M; m++) {
            int32_t *dst = &acc[(rt0 + lrt) * TR_M + m];
            *dst = first_chunk ? ol[m] : *dst + ol[m];
        }
    }
    TR_PA(mm_read, t1);
}

// DDR weights: one chunk of one row-tile (TR_M rows x kc columns) is fetched into this buffer, then packed into SRAM tiles.
static int8_t _ddr_raw_blk[TR_M * MM_MAX_CTILES * TR_N] __attribute__((aligned(16)));

static void _matmul_raw_core(const int8_t *A, int lda, uint32_t ddrA, const int8_t *x, int32_t *acc, int rows, int cols)
{
    if ((rows % TR_M) || (cols % TR_N)) return;          // exact tiling only
    if (A == 0 && ((cols % 16) || (lda % 16) || (ddrA % 16))) return;   // DDR bursts are 16-byte aligned
    const int RT = rows / TR_M;
    TR_PN(mm_calls, 1);
    *XLR2_MM_RAW = 1;
    for (int k0 = 0; k0 < cols; k0 += MM_MAX_CTILES * TR_N) {
        int kc = cols - k0;
        if (kc > MM_MAX_CTILES * TR_N) kc = MM_MAX_CTILES * TR_N;
        const int CT = kc / TR_N;
        TR_PT(tx);
        int rt_block = _mm_prologue(x + k0, CT, 1, 0);
        TR_PA(mm_x, tx);
        for (int rt0 = 0; rt0 < RT; rt0 += rt_block) {
            int nrt = (RT - rt0 < rt_block) ? RT - rt0 : rt_block;
            for (int lrt = 0; lrt < nrt; lrt++) {
                if (A) {
                    TR_PT(tp);
                    const int8_t *arow0 = A + (long)(rt0 + lrt) * TR_M * lda + k0;
                    for (int ct = 0; ct < CT; ct++)
                        _mm_pack_a_tile(lrt * CT + ct, arow0 + ct * TR_N, lda);
                    TR_PA(mm_pack, tp);
                } else {
                    TR_PT(td);
                    for (int m = 0; m < TR_M; m++)
                        load_from_ddr((volatile unsigned int *)(_ddr_raw_blk + m * kc),
                                      (volatile unsigned int)(ddrA + (uint32_t)((rt0 + lrt) * TR_M + m) * (uint32_t)lda + (uint32_t)k0),
                                      kc / 4, 0);
                    TR_PA(mm_ddr, td);
                    TR_PT(tp);
                    for (int ct = 0; ct < CT; ct++)
                        _mm_pack_a_tile(lrt * CT + ct, _ddr_raw_blk + ct * TR_N, kc);
                    TR_PA(mm_pack, tp);
                }
            }
            _mm_fire_block_raw(nrt, CT, rt0, acc, k0 == 0);
        }
    }
    *XLR2_MM_RAW = 0;
}

void tr_matmul_hw_raw_ld(const int8_t *A, int lda, const int8_t *x, int32_t *acc, int rows, int cols)
{
    _matmul_raw_core(A, lda, 0, x, acc, rows, cols);
}

void tr_matmul_hw_raw_ddr(uint32_t ddr_W, const int8_t *x, int32_t *acc, int rows, int cols)
{
    _matmul_raw_core(0, cols, ddr_W, x, acc, rows, cols);
}

void tr_matmul_hw_raw(const int8_t *A, const int8_t *x, int32_t *acc, int rows, int cols)
{
    tr_matmul_hw_raw_ld(A, cols, x, acc, rows, cols);
}

// ── Llama RMSNorm (cmds 0x07..0x0A) ──────────────────────────────────────────
// Issue one command. v != NULL stages 8 INT8 values with the usual convention
// (a_mat = b_vec = 0, c_vec[0..3] = v[0..3], ext_sram_b[4..7] = v[4..7]); v == NULL
// issues the command without staging (0x09). Waits for done and, if out != NULL,
// reads the 8 result bytes. a_mat/b_vec/ext_sram_b[0..3] must already be zero.
static void _xlr2_issue(uint32_t cmd, const int8_t *v)
{
    int i;
    TR_PT(t0);
    *XLR2_DONE      = 0;
    *XLR2_CMD       = cmd;
    *XLR2_REQ_MULT  = 1;
    *XLR2_REQ_SHIFT = 0;
    if (v) {
        for (i = 0; i < TR_M; i++) XLR2_CVEC[i]  = (int32_t)v[i];
        for (i = TR_M; i < TR_N; i++) XLR2_SRAMB[i] = v[i];
    }
    TR_PA(vpu_stage, t0);
    TR_PT(t1);
    XLR2_FIRE();
    while (!*XLR2_DONE);
    TR_PA(vpu_wait, t1); TR_PN(vpu_cmds, 1);
}

static void _xlr2_cmd(uint32_t cmd, const int8_t *v, int8_t *out)
{
    int i;
    _xlr2_issue(cmd, v);
    TR_PT(t0);
    if (out) for (i = 0; i < TR_N; i++) out[i] = XLR2_RESULT[i];
    TR_PA(vpu_read, t0);
}

// Same, for the commands whose result is 8 signed 12-bit codes (0x0A RMSNorm apply, 0x0C SwiGLU apply): int16 halfwords.
static void _xlr2_cmd16(uint32_t cmd, const int8_t *v, int16_t *out)
{
    int i;
    _xlr2_issue(cmd, v);
    TR_PT(t0);
    if (out) for (i = 0; i < TR_N; i++) out[i] = XLR2_RESULT16[i];
    TR_PA(vpu_read, t0);
}

int tr_rmsnorm_row(const int8_t *x, int16_t *out, int n)
{
    int t, i, log2n = 0, tiles = n / TR_N;

    if (n < TR_N || (n % TR_N) || n > (1 << 30)) return -1;   // whole 8-lane tiles
    while ((1 << log2n) < n) log2n++;                          // ceil(log2 n): the mean is a shift; rows that are not a power of two need the caller's sqrt(n / 2^log2n) factor

    for (i = 0; i < TR_M * TR_N; i++) XLR2_AMAT[i]  = 0;
    for (i = 0; i < TR_N;         i++) XLR2_BVEC[i]  = 0;
    for (i = 0; i < TR_M;         i++) XLR2_SRAMB[i] = 0;

    *XLR2_RMS_LOG2N = (uint32_t)log2n;
    for (t = 0; t < tiles; t++)                        // pass 1: sum of squares
        _xlr2_cmd(t ? CMD_RMS_SUM_NEXT : CMD_RMS_SUM_FIRST, x + t * TR_N, 0);
    _xlr2_cmd(CMD_RMS_SCALE, 0, 0);                    // inv_rms
    for (t = 0; t < tiles; t++)                        // pass 2: apply
        _xlr2_cmd16(CMD_RMS_APPLY, x + t * TR_N, out + t * TR_N);
    return 0;
}

void tr_softmax_tile(const int8_t *x, uint8_t *p, int8_t *z)
{
    int i;

    for (i = 0; i < TR_M * TR_N; i++) XLR2_AMAT[i]  = 0;
    for (i = 0; i < TR_N;         i++) XLR2_BVEC[i]  = 0;
    for (i = 0; i < TR_M;         i++) XLR2_SRAMB[i] = 0;

    _xlr2_cmd(CMD_SM_TILE, x, (int8_t *)p);            // result bytes 0..7 are unsigned probabilities
    *z = (int8_t)*XLR2_GAIN_WORD;                      // z shares the result line, word 2
}

void tr_attn_row(const int8_t *code, int n, const int8_t *V, int v_stride, int D, int32_t *y,
                 uint8_t *p, int8_t *z, uint8_t *live, uint32_t *resc)
{
    int t, i, d, T = (n + 7) / 8;
    int32_t a[TR_ATTN_MAX_D];
    int64_t y64[TR_ATTN_MAX_D];

    TR_PT(ta);
    for (t = 0; t < T; t++) {                          // hardware: probabilities and z of every 8-key tile
        int8_t x[8];
        int any = 0;
        for (i = 0; i < 8; i++) {
            int k = t * 8 + i;
            x[i] = (k < n) ? code[k] : (int8_t)-128;
            if (k < n && x[i] != -128) any = 1;
        }
        live[t] = (uint8_t)any;                        // a tile whose valid keys all sit at the floor is skipped
        tr_softmax_tile(x, p + t * 8, &z[t]);
    }
    TR_PA(at_tiles, ta);
    TR_PT(tb);
    tr_attn_combine(z, live, T, resc);                 // cross-tile logsumexp -> rescale factors
    TR_PA(at_combine, tb);
    TR_PT(tc);

    for (d = 0; d < D; d++) y64[d] = 0;
    for (t = 0; t < T; t++) {                          // P.V, tile by tile, rescaled
        if (!live[t]) continue;
        for (d = 0; d < D; d++) a[d] = 0;
        for (i = 0; i < 8 && t * 8 + i < n; i++) {
            int32_t pi = p[t * 8 + i];
            const int8_t *v = V + (t * 8 + i) * v_stride;
            for (d = 0; d < D; d++) a[d] += pi * v[d];
        }
        for (d = 0; d < D; d++) y64[d] += (int64_t)a[d] * (int64_t)resc[t];
    }
    for (d = 0; d < D; d++) y[d] = (int32_t)((y64[d] + (1 << 15)) >> 16);
    TR_PA(at_pv, tc);
}

static int32_t  _at_acc [TR_ATTN_MAX_SEQ + TR_M];
static int8_t   _at_code[TR_ATTN_MAX_SEQ];
static uint8_t  _at_p   [TR_ATTN_MAX_SEQ + 8];
static int8_t   _at_z   [TR_ATTN_MAX_SEQ / 8 + 1];
static uint8_t  _at_live[TR_ATTN_MAX_SEQ / 8 + 1];
static uint32_t _at_resc[TR_ATTN_MAX_SEQ / 8 + 1];

int tr_attention_head(const int8_t *q8, const int8_t *K, const int8_t *V, int Hkv, int kv, int D, int n,
                      int32_t score_mult, int32_t *y)
{
    if (D > TR_ATTN_MAX_D || (D % TR_N) || n + TR_M > TR_ATTN_MAX_SEQ) return -1;
    // scores on the MAC array: the K cache rows of this kv head are the A matrix (row stride Hkv*D); the query is the shared
    // vector. Rows are padded to a multiple of TR_M (the extra scores are never read).
    TR_PT(t0);
    tr_matmul_hw_raw_ld(K + kv * D, Hkv * D, q8, _at_acc, (n + TR_M - 1) / TR_M * TR_M, D);
    TR_PA(at_score, t0);
    TR_PT(t1);
    tr_attn_codes(_at_acc, n, score_mult, _at_code);
    TR_PA(at_codes, t1);
    tr_attn_row(_at_code, n, V + kv * D, Hkv * D, D, y, _at_p, _at_z, _at_live, _at_resc);
    return 0;
}

int tr_attention(const TrAttnCfg *cfg, const int8_t *Q, const int8_t *K, const int8_t *V,
                 int pos0, int nq, int8_t *out)
{
    const int H = cfg->H, Hkv = cfg->Hkv, D = cfg->D, g = H / Hkv;
    int32_t y[TR_ATTN_MAX_D];

    if (H % Hkv) return -1;
    for (int i = 0; i < nq; i++) {
        const int n = pos0 + i + 1;                        // causal: keys 0..pos0+i
        for (int h = 0; h < H; h++) {
            if (tr_attention_head(Q + (i * H + h) * D, K, V, Hkv, h / g, D, n, cfg->score_mult[h], y)) return -1;
            for (int d = 0; d < D; d++) {                  // requantize to int8, per output channel
                int64_t v = ((int64_t)y[d] * cfg->out_mult[h * D + d] + ((int64_t)1 << (cfg->out_shift - 1))) >> cfg->out_shift;
                out[(i * H + h) * D + d] = (int8_t)(v > 127 ? 127 : (v < -128 ? -128 : v));
            }
        }
    }
    return 0;
}

int tr_swiglu_row(const int8_t *gate, const int8_t *up, int16_t *out, int n)
{
    int g, i, groups = n / TR_N;

    if (n < TR_N || (n % TR_N)) return -1000;      // whole 8-lane groups only

    for (i = 0; i < TR_M * TR_N; i++) XLR2_AMAT[i]  = 0;
    for (i = 0; i < TR_N;         i++) XLR2_BVEC[i]  = 0;
    for (i = 0; i < TR_M;         i++) XLR2_SRAMB[i] = 0;

    for (g = 0; g < groups; g++) {                     // pass 1: running max of |silu * up|
        _xlr2_cmd(CMD_SW_SILU, gate + g * TR_N, 0);
        _xlr2_cmd(CMD_SW_MAX,  up   + g * TR_N, 0);
    }
    _xlr2_cmd(CMD_SW_GAIN, 0, 0);                      // row gain e, consumes the max
    int e = (int)*XLR2_GAIN_WORD;

    for (g = 0; g < groups; g++) {                     // pass 2: apply with the row gain
        _xlr2_cmd(CMD_SW_SILU,  gate + g * TR_N, 0);
        _xlr2_cmd16(CMD_SW_APPLY, up   + g * TR_N, out + g * TR_N);
    }
    return e;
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
static int8_t _ddr_tile_buf[TR_M * 768];   /* 3 072 B: limits cols to 768 (too small for Llama rows) */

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
// Alignment: cols/rows are multiples of TR_N/TR_M in every matmul and the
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
