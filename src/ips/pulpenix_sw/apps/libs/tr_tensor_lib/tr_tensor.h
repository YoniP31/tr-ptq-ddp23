#ifndef TR_TENSOR_H
#define TR_TENSOR_H

#include <stdint.h>

// ─── Hardware acceleration is the DEFAULT ────────────────────────────────────
// Accelerating the transformer on the XBOX MAC array is the whole point of this
// project, so the hardware path (matmul, attention, GELU/RMSNorm on the
// accelerator) is enabled by default.  Build with -DTR_SCALAR_FALLBACK to force
// the pure-software reference path (useful for A/B accuracy checks).
#if !defined(TR_SCALAR_FALLBACK) && !defined(TR_USE_HW_MATMUL)
#  define TR_USE_HW_MATMUL
#endif

// Hardware tile dimensions (tr_soc_top_int / XLR2)
#define TR_M 4   // output lanes per XLR2 call
#define TR_N 8   // VPU vector width / column tile size

// Maximum head_dim supported by tr_flash_attn_query's stack buffer.
// ViT-Tiny uses head_dim=16; 64 is a safe upper bound.
#define TR_MAX_HEAD_DIM 64

// Initialize the library (no-op currently; reserved for future hw state setup).
void tr_tensor_init(void);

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

// Diagnostic counter: number of CMD=0x04 fires that hit the poll timeout
// (hardware sequencer failed to signal done).  0 = every fire completed.
extern volatile uint32_t tr_mm_timeout_count;

// ── Fused matmul + nonlinear (hardware VPU) ──────────────────────────────────
// Accumulate INT32 in software, then for each M=4 row tile pass the INT32 acc
// as c_vec into XLR2 (dot=0 → passthrough) → requantize → VPU nonlinear.
void tr_matmul_gelu   (const int8_t *A, const int8_t *x, int8_t *y,
                       int rows, int cols, int32_t req_mult, int req_shift);
void tr_matmul_softmax(const int8_t *A, const int8_t *x, int8_t *y,
                       int rows, int cols, int32_t req_mult, int req_shift);
void tr_matmul_rmsnorm(const int8_t *A, const int8_t *x, int8_t *y,
                       int rows, int cols, int32_t req_mult, int req_shift);

// ── Standalone nonlinear (hardware VPU, N=8 element granularity) ─────────────
// Input INT8 is widened to INT32. Lanes 0..M-1 go via the requantizer; lanes
// M..N-1 route through XLR2_SRAMB → sram_a (RTL fix in tr_soc_top_int).
// All N=8 lanes carry real data, so reduction ops (softmax, rmsnorm) are correct.
void tr_gelu   (const int8_t *x, int8_t *out, int n);
void tr_softmax(const int8_t *x, int8_t *out, int n);
void tr_rmsnorm(const int8_t *x, int8_t *out, int n);

// Llama RMSNorm of one row (no gamma): out = sat8(round(x * inv_rms / 256)).
// n must be a power of two >= 8 (Llama-3.2-1B: 2048). Host-sequenced over 8-lane
// tiles with commands 0x07/0x08 (sum of squares), 0x09 (scale), 0x0A (apply);
// bit-exact to rms_* in emulation/tr_math_model.hpp. Returns 0, or -1 if n is
// invalid. Needs the tiled-RMSNorm RTL (not the removed single-tile cmd 0x03).
int tr_rmsnorm_row(const int8_t *x, int8_t *out, int n);

// Row-wise softmax over n INT8 values → INT8 output in [0, 127].
// Computes softmax across the full row (not per M=4 group). Uses a fixed-point
// exp(-k) LUT where k = max(x) - x[i]. No hardware accelerator required.
// Designed for attention weight rows in the transformer encoder.
void tr_softmax_row(const int8_t *x, int8_t *out, int n);

// ── Flash attention (CPU-only, single head) ──────────────────────────────────
// Computes attention for one query vector using online softmax (no N×N matrix).
//
// Q_vec : (head_dim,)            INT8  query vector
// K     : (seq_len × head_dim,)  INT8  key matrix, row-major
// V_T   : (head_dim × seq_len,)  INT8  value matrix transposed, row-major
// out   : (head_dim,)            INT8  output
//
// Uses the same Q24 EXP_LUT as tr_softmax_row.
// Normalises the weighted V sum by scaling ×127/l before attn requantisation
// so results are equivalent to tr_softmax_row → tr_matmul within ±1 LSB.
void tr_flash_attn_query(const int8_t *Q_vec,
                          const int8_t *K,
                          const int8_t *V_T,
                          int8_t *out,
                          int seq_len, int head_dim,
                          int32_t score_mult, int score_shift,
                          int32_t attn_mult,  int attn_shift);

// ── CPU-only ops ─────────────────────────────────────────────────────────────
// Element-wise saturating add: x[i] += b[i], result clamped to [-128, 127]
void tr_add(int8_t *x, const int8_t *b, int n);

// ── Software LayerNorm + bias-add (RISC-V core, NOT the XBOX HW sequencer) ──
// Real LayerNorm (mean-subtract, variance-normalize, learned per-channel
// affine weight/bias) -- replaces the HW RMSNorm-per-8-group primitive, which
// has no mean-subtraction or affine and was measured to collapse real-image
// classification accuracy to 0% for this checkpoint's actual weights (which
// use real LayerNorm at every norm point). See docs/platform/known_issues.md.
// x/out: (n,) int8. weight/bias: (n,) float32. out_scale: float scale the
// int8 output is requantized to (see scales.h's LN_SCALE_* arrays).
void tr_sw_layernorm(const int8_t *x, int8_t *out, int n,
                     const float *weight, const float *bias, float out_scale);

// Add a float bias to an int8 tensor via dequant(scale) -> add -> requant(scale).
// y: (n,) int8, updated in place. bias: (n,) float32. scale: see scales.h's
// OP_SCALE_* arrays (the bias-owning op's own output scale).
void tr_sw_add_bias(int8_t *y, const float *bias, int n, float scale);

// Same as tr_sw_add_bias, but streams the (n,) float32 bias from a DDR byte
// address in small chunks instead of requiring it preloaded into TCDM --
// use this when the bias array would otherwise need to stay resident
// alongside other per-block buffers (see tr_vit_block_ddr's TCDM budget).
void tr_sw_add_bias_ddr(int8_t *y, uint32_t ddr_bias_addr, int n, float scale);

// ── ViT encoder block (reusable, multi-layer) ────────────────────────────────

// Dimensions and quantization scales for one ViT encoder block.
typedef struct {
    int     seq_len, dim, n_heads, ffn_dim;
    int32_t proj_mult,     proj_shift;
    int32_t score_mult,    score_shift;
    int32_t attn_mult,     attn_shift;
    int32_t oproj_mult,    oproj_shift;
    int32_t ffn_gate_mult, ffn_gate_shift;
    int32_t ffn_down_mult, ffn_down_shift;

    // ── Software LayerNorm + bias-add (RISC-V core, NOT the XBOX HW sequencer) ──
    // Real LayerNorm (mean-subtract, variance-normalize, learned per-channel
    // affine) replaces the HW RMSNorm-per-8-group primitive at both per-block
    // norm points, and every linear layer's bias (previously omitted
    // entirely) is added via dequant->add->requant around the HW matmul.
    // See docs/platform/known_issues.md. DDR addresses of the float32 norm/bias data
    // (see tools/data/weight_layout.h's DDR_ADDR_NORM1_W(i) etc).
    uint32_t ddr_norm1_w, ddr_norm1_b, ddr_norm2_w, ddr_norm2_b;
    uint32_t ddr_b_Q, ddr_b_K, ddr_b_V, ddr_b_O, ddr_b_gate, ddr_b_down;
    // Float scale for each software-LayerNorm's requantized int8 output, and
    // float scale_y for each bias-add's dequant/requant (see scales.h's
    // LN_SCALE_*/OP_SCALE_* arrays).
    float   ln1_scale, ln2_scale;
    float   proj_scale, oproj_scale, ffn_gate_scale, ffn_down_scale;
} TrVitBlockCfg;

// Run one complete pre-norm ViT encoder block in-place.
// x : (seq_len × dim) INT8 flat row-major buffer — updated in place.
// W_Q/K/V : (dim × dim);  W_O : (dim × dim)
// W_gate  : (ffn_dim × dim);  W_down : (dim × ffn_dim)
// Uses VLA stack buffers — safe for the small test dimensions in Phase 5a.
void tr_vit_block(int8_t *x,
                  const int8_t *W_Q, const int8_t *W_K, const int8_t *W_V,
                  const int8_t *W_O, const int8_t *W_gate, const int8_t *W_down,
                  const TrVitBlockCfg *cfg);

// ── DDR-streaming variants (Phase 6 / full ViT-Tiny) ────────────────────────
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

// Tiled matmul + GELU streaming weight rows from DDR.
void tr_matmul_gelu_ddr(uint32_t ddr_W, const int8_t *x, int8_t *y,
                        int rows, int cols, int32_t mult, int shift);

// Full pre-norm ViT encoder block with all weight matrices streamed from DDR.
// Uses static internal buffers sized for ViT-Tiny (seq_len≤197, dim≤192,
// ffn_dim≤768). Not reentrant. x is updated in place.
void tr_vit_block_ddr(int8_t *x,
                      uint32_t ddr_W_Q, uint32_t ddr_W_K, uint32_t ddr_W_V,
                      uint32_t ddr_W_O, uint32_t ddr_W_gate, uint32_t ddr_W_down,
                      const TrVitBlockCfg *cfg);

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