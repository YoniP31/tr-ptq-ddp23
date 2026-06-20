#ifndef TR_TENSOR_H
#define TR_TENSOR_H

#include <stdint.h>

// Hardware tile dimensions (tr_soc_top_int / XLR2)
#define TR_M 4   // output lanes per XLR2 call
#define TR_N 8   // VPU vector width / column tile size

// Initialize the library (no-op currently; reserved for future hw state setup).
void tr_tensor_init(void);

// ── Linear matmul ────────────────────────────────────────────────────────────
// y[rows] = quantize(A[rows×cols] * x[cols])
// Uses software INT32 accumulation; safe for any rows/cols (no alignment req.).
// req_mult, req_shift: output = clamp((acc * mult) >> shift, -128, 127)
void tr_matmul(const int8_t *A, const int8_t *x, int8_t *y,
               int rows, int cols, int32_t req_mult, int req_shift);

// ── Fused matmul + nonlinear (hardware VPU) ──────────────────────────────────
// Accumulate INT32 in software, then for each M=4 row tile pass the INT32 acc
// as c_vec into XLR2 (dot=0 → passthrough) → requantize → VPU nonlinear.
void tr_matmul_gelu   (const int8_t *A, const int8_t *x, int8_t *y,
                       int rows, int cols, int32_t req_mult, int req_shift);
void tr_matmul_softmax(const int8_t *A, const int8_t *x, int8_t *y,
                       int rows, int cols, int32_t req_mult, int req_shift);
void tr_matmul_rmsnorm(const int8_t *A, const int8_t *x, int8_t *y,
                       int rows, int cols, int32_t req_mult, int req_shift);

// ── Standalone nonlinear (hardware VPU, M=4 element granularity) ─────────────
// Input INT8 is widened to INT32 and passed through the requantizer (mult=1,
// shift=0) before the VPU. Output is M=4 INT8 per call.
// NOTE: tr_softmax operates per M=4 group, NOT over the full vector.
//       For attention row-wise softmax, use flash attention (Phase 7).
void tr_gelu   (const int8_t *x, int8_t *out, int n);
void tr_softmax(const int8_t *x, int8_t *out, int n);
void tr_rmsnorm(const int8_t *x, int8_t *out, int n);

// ── CPU-only ops ─────────────────────────────────────────────────────────────
// Element-wise saturating add: x[i] += b[i], result clamped to [-128, 127]
void tr_add(int8_t *x, const int8_t *b, int n);

#endif // TR_TENSOR_H