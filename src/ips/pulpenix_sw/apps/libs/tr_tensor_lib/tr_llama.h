#ifndef TR_LLAMA_H
#define TR_LLAMA_H
/*
 * One Llama decoder layer on the platform, token by token (reference: tools/models/layer_fw.py, which this code reproduces bit for bit).
 *
 * Float32 residual stream on the CPU (soft-float), int8 matmuls on the MAC array with exact int32 accumulators (tr_matmul_hw_raw)
 * dequantized on the CPU, RMSNorm / softmax tiles / SwiGLU on the VPU, integer attention around the softmax tile (tr_attn_*).
 * Weights are int8 [out][in] row-major with per-row float scales (out % 4 == 0, in % 8 == 0). Weights, scales, RMSNorm gammas and
 * RoPE tables can each live in TCM (pointer) or in DDR (byte address, 16-byte aligned, DDR dims multiples of 16 columns); DDR data is
 * streamed through small buffers, so a layer never has to fit in TCM.
 */
#include <stdint.h>

#define TR_LLAMA_SBUF 64                        // floats per streamed chunk (multiple of 4)

typedef struct {
    int hidden, H, Hkv, D, ffn;                 // hidden: multiple of 8 (RMSNorm row; non-powers of two are corrected in _rms); H*D == hidden for Llama
} TrLlamaCfg;

typedef struct { const float *p; uint32_t ddr; } TrVec;     // float vector in TCM (p != NULL) or DDR (byte address)
typedef struct {                                // int8 matrix [rows][cols] with per-row float scales
    const int8_t *w;  uint32_t ddr_w;           // TCM pointer, or (w == NULL) DDR byte address
    TrVec s;                                    // per-row weight scales [rows]
} TrMat;

typedef struct {
    TrVec ln1, ln2;                             // RMSNorm gammas [hidden]
    TrMat Wq, Wk, Wv, Wo, Wg, Wu, Wd;
    TrVec cos, sin;                             // RoPE tables [position][D]
    const float   *q_scale, *k_scale, *v_scale; // static per-head activation scales [H], [Hkv], [Hkv]
    const int32_t *score_mult;                  // [H]: round(q_scale * k_scale / sqrt(D) * 16 * 2^20)
} TrLlamaLayer;

typedef struct {
    int8_t *K, *V;                              // KV cache [position][Hkv][D]
} TrKv;

typedef struct {                                // caller-provided work buffers (sizes in elements)
    float   *xn;                                // hidden
    float   *q;                                 // H*D
    float   *k, *v;                             // Hkv*D each
    float   *attn;                              // H*D
    float   *tmp;                               // hidden
    float   *sbuf;                              // TR_LLAMA_SBUF floats: streaming buffer for DDR vectors
    float   *rope;                              // 2*D floats: cos, sin of the current position
    float   *gate, *up;                         // ffn each
    int8_t  *x8;                                // max(hidden, H*D, ffn)
    int8_t  *g8, *u8;                           // ffn each
    int16_t *y16;                               // ffn: 12-bit RMSNorm (hidden used) and SwiGLU (ffn) output codes
    int8_t  *q8;                                // H*D
    int32_t *acc;                               // max(hidden, H*D, ffn)
} TrLlamaScratch;

// Process one token: x[hidden] (float32 residual, updated in place) at position pos; appends its K/V to the cache.
// Returns 0, or a negative code if a dimension is unsupported.
int tr_llama_layer(const TrLlamaCfg *c, const TrLlamaLayer *w, TrKv *kv, TrLlamaScratch *s, float *x, int pos);


// Embedding table, final RMSNorm and (tied) LM head, all in DDR.
typedef struct {
    int vocab;
    uint32_t embed;                             // bf16 [vocab][hidden]
    TrVec final_norm;                           // f32 [hidden]
    uint32_t lm_w;                              // int8 [vocab][hidden]: the embedding quantized per row
    TrVec lm_s;                                 // f32 [vocab]: row scales
} TrLlamaHead;

// x[hidden] = float32 embedding row of `token` (bf16 widened by a 16-bit shift). buf: hidden uint16 of scratch.
void tr_llama_embed(const TrLlamaHead *hd, int hidden, int token, float *x, uint16_t *buf);

// Final VPU RMSNorm + LM head on x[hidden]; the LM head runs as raw int8 matmuls over chunks of `hidden` vocabulary rows.
// Returns the argmax token (first maximum); logits_out (vocab floats) may be NULL.
int tr_llama_head(const TrLlamaCfg *c, const TrLlamaHead *hd, TrLlamaScratch *s, const float *x, float *logits_out);

#ifdef TR_PROFILE
// Cycle profile of tr_llama_layer (build with -DTR_PROFILE, see tr_tensor.h). Steps of one token, then the soft-float kernels with their
// element counts (cycles / elements = cycles per element, loop overhead included).
typedef struct {
    uint32_t rms1, qkv, rope, kvq, attn, o, rms2, gu, swiglu, down;     // the ten steps of tr_llama_layer, in order
    uint32_t qd_c, qd_n;          // _quant_dyn (max pass + quantize pass)
    uint32_t dq_c, dq_n;          // _dequant (scales streamed from DDR or TCM; DDR loads included)
    uint32_t vec_c, vec_n;        // _vec DDR loads of scales / gamma / RoPE tables (floats), also inside dq_c and gm_c
    uint32_t gm_c, gm_n;          // RMSNorm output: decode, gamma multiply and non-power-of-two correction (gamma loads included)
    uint32_t corr_c, corr_n;      // _rms_corr (once per RMSNorm row)
    uint32_t rope_c, rope_n;      // _rope (elements rotated)
    uint32_t res_c, res_n;        // residual adds
    uint32_t q8_c, q8_n;          // static int8 codes of q, k, v (KV cache writes)
    uint32_t sw_c, sw_n;          // SwiGLU CPU side: gate codes, up quantization, ffn_h decode (excluding tr_swiglu_row)
} TrLayerProf;
extern volatile TrLayerProf tr_lprof;
void tr_lprof_reset(void);
// The layer's private kernels, callable for measurements at full sizes.
float tr_prof_quant_dyn(const float *v, int n, int8_t *q);
void  tr_prof_dequant(const TrMat *m, const int32_t *acc, float xs, int rows, float *sbuf, float *out);
void  tr_prof_rms(const float *x, const TrVec *gamma, int n, int8_t *x8, int16_t *y16, float *sbuf, float *xn);
void  tr_prof_rope(float *x, int heads, int D, const float *cos, const float *sin);
#endif

#endif
