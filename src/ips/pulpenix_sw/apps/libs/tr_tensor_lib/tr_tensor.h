#ifndef TR_TENSOR_H
#define TR_TENSOR_H

#include <stdint.h>

// ─── Hardware acceleration is the DEFAULT ────────────────────────────────────
// The hardware path (streaming matmul and the VPU operators on the XBOX
// accelerator) is enabled by default.  Build with -DTR_SCALAR_FALLBACK to force
// the pure-software reference path (useful for A/B accuracy checks).
#if !defined(TR_SCALAR_FALLBACK) && !defined(TR_USE_HW_MATMUL)
#  define TR_USE_HW_MATMUL
#endif

// Hardware tile dimensions (tr_soc_top_int / XLR2)
#define TR_M 4   // output lanes per XLR2 call
#define TR_N 8   // VPU vector width / column tile size

// Initialize the library (no-op currently; reserved for future hw state setup).
void tr_tensor_init(void);

// ── Cycle profile (build with -DTR_PROFILE; default builds compile none of it) ──
// Region timers read the core's cycle counter (CSR 0x780, enabled by enable_cycle_count()) and accumulate into tr_prof.
// "wait" regions run from the trigger write to the observed done flag (the accelerator busy time as seen by the CPU, polling
// included); "stage" regions are the CPU writes into the accelerator SRAM / registers; "read" regions the result readback.
#ifdef TR_PROFILE
typedef struct {
    uint32_t mm_x, mm_pack, mm_ddr, mm_wait, mm_read, mm_fires, mm_tiles, mm_calls;   // streaming matmul (raw mode)
    uint32_t vpu_stage, vpu_wait, vpu_read, vpu_cmds;                                 // VPU commands (RMSNorm, SwiGLU, softmax)
    uint32_t at_score, at_codes, at_tiles, at_combine, at_pv;                          // tr_attention_head parts (at_tiles: VPU tile loop)
} TrProf;
extern volatile TrProf tr_prof;
static inline uint32_t tr_cyc(void) { uint32_t c; __asm__ volatile ("csrr %0, 0x780" : "=r"(c) : : "memory"); return c; }
#define TR_PT(v)           uint32_t v = tr_cyc()
#define TR_PA(field, t0)   (tr_prof.field += tr_cyc() - (t0))
#define TR_PN(field, n)    (tr_prof.field += (uint32_t)(n))
void tr_prof_reset(void);
#else
#define TR_PT(v)
#define TR_PA(field, t0)
#define TR_PN(field, n)
#endif

// ── Linear matmul ────────────────────────────────────────────────────────────
// y[rows] = quantize(A[rows×cols] * x[cols])
// Uses software INT32 accumulation; safe for any rows/cols (no alignment req.).
// req_mult, req_shift: output = clamp((acc * mult) >> shift, -128, 127)
void tr_matmul(const int8_t *A, const int8_t *x, int8_t *y,
               int rows, int cols, int32_t req_mult, int req_shift);

// ── Hardware streaming matmul (XBOX CMD=0x04) ────────────────────────────────
// Offloads the full rows×cols matmul to the tr_soc_top_int streaming sequencer:
// stages A/B tiles into XBOX SRAM, fires CMD=0x04 (INT32 accumulate over the
// whole contraction in the MAC array), then reads back requantized rows.
// Output row-tiles are processed in SRAM-sized blocks; x is staged once.
// Numerically identical to tr_matmul: clamp((acc * mult) >> shift, -128, 127).
// Requires rows % TR_M == 0, cols % TR_N == 0, and cols/TR_N <= 112; otherwise
// it transparently falls back to the scalar tr_matmul.
void tr_matmul_hw(const int8_t *A, const int8_t *x, int8_t *y,
                  int rows, int cols, int32_t req_mult, int req_shift);

// Raw-accumulator matmul: acc[rows] = A[rows x cols] * x[cols] as exact int32 (requantizer bypassed). Splits long contractions
// into chunks of 896 columns and adds the partial sums on the CPU. Requires rows % TR_M == 0 and cols % TR_N == 0 (otherwise returns
// without writing). This is the path of the W8A8 flow: the CPU dequantizes acc * x_scale * w_scale[row] in float.
void tr_matmul_hw_raw(const int8_t *A, const int8_t *x, int32_t *acc, int rows, int cols);
// Same with a row stride lda (bytes between rows of A), e.g. one kv head of a [position][Hkv][D] cache.
void tr_matmul_hw_raw_ld(const int8_t *A, int lda, const int8_t *x, int32_t *acc, int rows, int cols);

// Same with the weight matrix [rows][cols] int8 row-major in DDR at byte address ddr_W (16-byte aligned, cols % 16 == 0): each
// row-tile is streamed in through load_from_ddr, so the matrix never has to fit in TCM.
void tr_matmul_hw_raw_ddr(uint32_t ddr_W, const int8_t *x, int32_t *acc, int rows, int cols);

// Diagnostic counter: number of CMD=0x04 fires that hit the poll timeout
// (hardware sequencer failed to signal done).  0 = every fire completed.
extern volatile uint32_t tr_mm_timeout_count;

// Llama RMSNorm of one row (no gamma): out = sat12(round(x * inv_rms / 64)), a signed 12-bit Q6.6 code (real value = out / 64).
// n must be a multiple of 8 (Llama-3.2-1B: 2048, 3B: 3072). The mean is a right shift by ceil(log2 n), so for a row that is not a power of two the
// result is too large by sqrt(2^ceil(log2 n) / n); the caller multiplies the gamma-scaled output by sqrt(n / 2^ceil(log2 n)) (tr_llama.c). Host-sequenced over 8-lane
// tiles with commands 0x07/0x08 (sum of squares), 0x09 (scale: the reciprocal-sqrt unit on the ln lane's mean), 0x0A (apply);
// bit-exact to rms2_* in emulation/tr_math_model.hpp (vpu_ops.HW). Returns 0, or -1 if n is
// invalid. The apply result is read as 8 sign-extended int16 halfwords (MEM1 line 4, words 0-3).
int tr_rmsnorm_row(const int8_t *x, int16_t *out, int n);

// Llama softmax tile (command 0x01): x holds 8 scores in Q4.4 (int8). p receives the 8 probabilities (Q0.8, 0..255)
// computed against the tile's own maximum, z receives sat8(max + ln(sum exp(x - max))) (Q4.4), the offset a flash-style
// CPU combines across tiles. Bit-exact to softmax_hw_model_ex in emulation/tr_math_model.hpp.
void tr_softmax_tile(const int8_t *x, uint8_t *p, int8_t *z);

// Llama attention, one query row of one head, softmax on the VPU and the rest in integers (tr_attn_int.h,
// reference tools/models/attn_int.py). code[0..n-1]: Q4.4 scores relative to the row maximum (tr_attn_codes);
// V: n rows of D int8 at a stride of v_stride bytes (D <= TR_ATTN_MAX_D); y[D] receives sum_k softmax_k * V[k] * 255 (int32; scale it with the V scale / 255).
// Scratch supplied by the caller, T = ceil(n / 8): p[8*T], z[T], live[T], resc[T].
#define TR_ATTN_MAX_D 128
void tr_attn_row(const int8_t *code, int n, const int8_t *V, int v_stride, int D, int32_t *y,
                 uint8_t *p, int8_t *z, uint8_t *live, uint32_t *resc);

// Multi-head GQA causal attention, all integer around the VPU softmax tile (reference: attention_int in tools/models/attn_int.py).
// Q: nq x H x D int8 for the query rows at positions pos0..pos0+nq-1; K, V: caches [position][Hkv][D] int8 holding at least
// pos0+nq positions plus up to TR_M-1 readable rows after them (the score matmul is padded to whole row-tiles).
// out: nq x H x D int8. D must be a multiple of TR_N. Scores run on the MAC array (raw int32 matmul).
#ifndef TR_ATTN_MAX_SEQ
#define TR_ATTN_MAX_SEQ 1024                       // longest attended sequence (static scratch, about 7 KB)
#endif
typedef struct {
    int H, Hkv, D;
    const int32_t *score_mult;                     // [H]: round(scale_q * scale_k / sqrt(D) * 16 * 2^20)
    const int32_t *out_mult;                       // [H*D]: output requantizer, out = sat8((y * mult + 2^(s-1)) >> s)
    int out_shift;
} TrAttnCfg;
// One head of one query row: q8[D] against the first n positions of the caches (kv = kv head index); y[D] as in tr_attn_row.
int tr_attention_head(const int8_t *q8, const int8_t *K, const int8_t *V, int Hkv, int kv, int D, int n,
                      int32_t score_mult, int32_t *y);
int tr_attention(const TrAttnCfg *cfg, const int8_t *Q, const int8_t *K, const int8_t *V,
                 int pos0, int nq, int8_t *out);

// Llama SwiGLU of one row: out = sat12(round_shift(4 * silu(gate) * up, 10 - e)) with the per-row gain e (chosen so that the largest |prod|
// fits 2047); the codes are signed 12-bit, read as int16 halfwords.
// Two host-sequenced passes over 8-lane groups: commands 0x05/0x06 per group (silu, running max), 0x0B (gain),
// then 0x05/0x0C per group (apply). n must be a multiple of 8 (Llama-3.2-1B: 8192). Returns the row gain e
// (real value = out * 2^-e * up_scale), or -1000 if n is invalid. Bit-exact to sw2_* in emulation/tr_math_model.hpp (vpu_ops.HW).
int tr_swiglu_row(const int8_t *gate, const int8_t *up, int16_t *out, int n);

// ── CPU-only ops ─────────────────────────────────────────────────────────────
// Element-wise saturating add: x[i] += b[i], result clamped to [-128, 127]
void tr_add(int8_t *x, const int8_t *b, int n);

// ── DDR-streaming variants  ────────────────────────
// These accept DDR byte addresses instead of in-TCDM pointers.
// Weights are loaded M=4 rows at a time from DDR into a small stack buffer;
// the full weight matrix never resides in TCDM simultaneously.
// Constraints: rows and cols must each be multiples of 16 (required by
// load_from_ddr's 4-word granularity and DDR 16-byte address alignment).

// Tiled matmul streaming weight rows from DDR.
void tr_matmul_ddr(uint32_t ddr_W, const int8_t *x, int8_t *y,
                   int rows, int cols, int32_t mult, int shift);

// Hardware streaming matmul with weights streamed from DDR (drop-in for
// tr_matmul_ddr): stages weight/activation tiles into XBOX SRAM and offloads the
// contraction to the CMD=0x04 sequencer.  Same alignment/fallback rules as
// tr_matmul_hw.
void tr_matmul_ddr_hw(uint32_t ddr_W, const int8_t *x, int8_t *y,
                      int rows, int cols, int32_t req_mult, int req_shift);

// Weight-stationary hardware matmul over many tokens: Y[t] = W · X[t] for
// t in [0,n_tokens).  Each weight row-block is staged into XBOX SRAM once and
// fired against all tokens, so W is read from DDR once instead of per token —
// the key to a net speedup.  X_all[t] = X_all + t*cols, Y_all[t] = Y_all + t*rows.
// Same alignment/fallback rules as tr_matmul_hw.
void tr_matmul_ws_hw(uint32_t ddr_W, const int8_t *X_all, int8_t *Y_all,
                     int n_tokens, int rows, int cols,
                     int32_t req_mult, int req_shift);

// ── XLR3: intra-SRAM copy engine ─────────────────────────────────────────────
// Copy num_lines full SRAM lines (32 bytes each) from (src_mem, src_line) to
// (dst_mem, dst_line). Blocks until hardware done flag is set.
// src_mem, dst_mem: 0 or 1. src/dst line: 0-255. num_lines: 1-255.
void tr_dma_copy(int src_mem, int src_line, int dst_mem, int dst_line, int num_lines);

// DDR → XBOX SRAM weight loader (uses existing DDR lib, runs on CPU).
// Loads num_rows × num_cols INT8 weights from DDR into SRAM starting at
// (sram_mem, sram_start_line). num_cols must be <= 32 (one SRAM line = 32 bytes).
// Rows are packed: each row occupies ceil(num_cols/32) lines, padded to 32 bytes.
void tr_load_weights(uint32_t ddr_addr, int sram_mem, int sram_start_line,
                     int num_rows, int num_cols);

#endif // TR_TENSOR_H