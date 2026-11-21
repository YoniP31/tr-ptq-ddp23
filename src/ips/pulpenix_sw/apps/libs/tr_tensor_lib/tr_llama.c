#include "tr_llama.h"
#include "tr_tensor.h"

// ── float32 helpers: only + - * / and conversions, in a fixed order (layer_fw.py mirrors them exactly) ──────────────────
static inline int _round_away(float q)
{
    return (int)(q >= 0.0f ? q + 0.5f : q - 0.5f);
}

static inline int8_t _clamp8(int v)
{
    return (int8_t)(v > 127 ? 127 : (v < -128 ? -128 : v));
}

#ifdef TR_PROFILE
volatile TrLayerProf tr_lprof;
// volatile counter: keeps the compiler from turning the loop into a one-store PULP hardware loop, which cleared only the first word in RTL simulation
void tr_lprof_reset(void) { volatile uint32_t *p = (volatile uint32_t *)&tr_lprof; for (volatile unsigned i = 0; i < sizeof(TrLayerProf) / 4; i++) p[i] = 0; }
#define TR_LA(field, t0)        (tr_lprof.field += tr_cyc() - (t0))
#define TR_LK(c, n, t0, cnt)    (tr_lprof.c += tr_cyc() - (t0), tr_lprof.n += (uint32_t)(cnt))
#else
#define TR_LA(field, t0)
#define TR_LK(c, n, t0, cnt)
#endif

// Dynamic per-vector int8 quantization; returns the scale (max|v| / 127, or 1 for an all-zero vector).
static float _quant_dyn(const float *v, int n, int8_t *q)
{
    TR_PT(t0);
    float m = 0.0f;
    for (int i = 0; i < n; i++) { float a = v[i] < 0.0f ? -v[i] : v[i]; if (a > m) m = a; }
    float s = (m > 0.0f) ? m / 127.0f : 1.0f;
    for (int i = 0; i < n; i++) q[i] = _clamp8(_round_away(v[i] / s));
    TR_LK(qd_c, qd_n, t0, n);
    return s;
}

#include <ddr_lib.h>

// n floats (multiple of 4) at element offset off of a TCM/DDR vector; DDR data lands in buf.
static const float *_vec(const TrVec *v, int off, int n, float *buf)
{
    if (v->p) return v->p + off;
    TR_PT(t0);
    load_from_ddr((volatile unsigned int *)buf, (volatile unsigned int)(v->ddr + (uint32_t)off * 4u), n, 0);
    TR_LK(vec_c, vec_n, t0, n);
    return buf;
}

// acc = W . x8 on the MAC array (weights from TCM or DDR).
static void _matmul(const TrMat *m, const int8_t *x8, int32_t *acc, int rows, int cols)
{
    if (m->w) tr_matmul_hw_raw(m->w, x8, acc, rows, cols);
    else      tr_matmul_hw_raw_ddr(m->ddr_w, x8, acc, rows, cols);
}

// out[r] = (acc[r] * xs) * ws[r], with the row scales streamed in chunks.
static void _dequant(const TrMat *m, const int32_t *acc, float xs, int rows, float *sbuf, float *out)
{
    TR_PT(t0);
    for (int r0 = 0; r0 < rows; r0 += TR_LLAMA_SBUF) {
        int n = rows - r0 < TR_LLAMA_SBUF ? rows - r0 : TR_LLAMA_SBUF;
        const float *ws = _vec(&m->s, r0, n, sbuf);
        for (int r = 0; r < n; r++) out[r0 + r] = ((float)acc[r0 + r] * xs) * ws[r];
    }
    TR_LK(dq_c, dq_n, t0, rows);
}

// out = W . x with x quantized dynamically.
static void _linear(const TrMat *m, const float *x, int rows, int cols, int8_t *x8, int32_t *acc, float *sbuf, float *out)
{
    float xs = _quant_dyn(x, cols, x8);
    _matmul(m, x8, acc, rows, cols);
    _dequant(m, acc, xs, rows, sbuf, out);
}

// sqrt(n / 2^ceil(log2 n)) in float32 by a fixed Newton iteration (no libm): the correction for a row that is not a power of two (1.0f exactly for
// a power of two). Bit-identical to vpu_ops.rms_corr.
static float _rms_corr(int n)
{
    int l = 0;
    while ((1 << l) < n) l++;
    float r = (float)n / (float)(1 << l), s = 1.0f;
    for (int i = 0; i < 6; i++) s = 0.5f * (s + r / s);
    return s;
}

// VPU RMSNorm of x[n] (a multiple of 8): xn = ((y_code / 64) * gamma) * sqrt(n / 2^ceil(log2 n)), y_code a signed 12-bit Q6.6 code.
static void _rms(const float *x, const TrVec *gamma, int n, int8_t *x8, int16_t *y16, float *sbuf, float *xn)
{
    _quant_dyn(x, n, x8);
    tr_rmsnorm_row(x8, y16, n);
    TR_PT(t0);
    const float corr = _rms_corr(n);
    TR_LK(corr_c, corr_n, t0, 1);
    TR_PT(t1);
    for (int i0 = 0; i0 < n; i0 += TR_LLAMA_SBUF) {
        int m = n - i0 < TR_LLAMA_SBUF ? n - i0 : TR_LLAMA_SBUF;
        const float *g = _vec(gamma, i0, m, sbuf);
        for (int i = 0; i < m; i++) xn[i0 + i] = (((float)y16[i0 + i] * 0.015625f) * g[i]) * corr;
    }
    TR_LK(gm_c, gm_n, t1, n);
}

// RoPE on `heads` vectors of length D (rotate-half convention): x*cos + rot(x)*sin.
static void _rope(float *x, int heads, int D, const float *cos, const float *sin)
{
    const int half = D / 2;
    TR_PT(t0);
    for (int h = 0; h < heads; h++) {
        float *v = x + h * D;
        for (int i = 0; i < half; i++) {
            float a = v[i], b = v[i + half];
            v[i]        = (a * cos[i])        + ((-b) * sin[i]);
            v[i + half] = (b * cos[i + half]) + (a * sin[i + half]);
        }
    }
    TR_LK(rope_c, rope_n, t0, heads * D);
}

static inline float _pow2(int e)               // 2^e as float32 (|e| < 126)
{
    union { float f; uint32_t u; } c;
    c.u = (uint32_t)(127 + e) << 23;
    return c.f;
}

int tr_llama_layer(const TrLlamaCfg *c, const TrLlamaLayer *w, TrKv *kv, TrLlamaScratch *s, float *x, int pos)
{
    const int hid = c->hidden, H = c->H, Hkv = c->Hkv, D = c->D, ffn = c->ffn, g = H / Hkv;
    const int qd = H * D, kd = Hkv * D;
    if ((hid % 8) || (ffn % 8) || (D % 8) || (D & 1) || (H % Hkv)) return -1;

    // attention block
    TR_PT(ts0);
    _rms(x, &w->ln1, hid, s->x8, s->y16, s->sbuf, s->xn);
    TR_LA(rms1, ts0);
    TR_PT(ts1);
    {
        float xs = _quant_dyn(s->xn, hid, s->x8);          // one quantization feeds q, k and v
        _matmul(&w->Wq, s->x8, s->acc, qd, hid); _dequant(&w->Wq, s->acc, xs, qd, s->sbuf, s->q);
        _matmul(&w->Wk, s->x8, s->acc, kd, hid); _dequant(&w->Wk, s->acc, xs, kd, s->sbuf, s->k);
        _matmul(&w->Wv, s->x8, s->acc, kd, hid); _dequant(&w->Wv, s->acc, xs, kd, s->sbuf, s->v);
    }
    TR_LA(qkv, ts1);
    TR_PT(ts2);
    {
        const float *cs = _vec(&w->cos, pos * D, D, s->rope);            // cos and sin of this position
        const float *sn = _vec(&w->sin, pos * D, D, s->rope + D);
        _rope(s->q, H,   D, cs, sn);
        _rope(s->k, Hkv, D, cs, sn);
    }
    TR_LA(rope, ts2);
    TR_PT(ts3);

    for (int h = 0; h < H; h++)
        for (int d = 0; d < D; d++) s->q8[h * D + d] = _clamp8(_round_away(s->q[h * D + d] / w->q_scale[h]));
    for (int j = 0; j < Hkv; j++)
        for (int d = 0; d < D; d++) {
            kv->K[(pos * Hkv + j) * D + d] = _clamp8(_round_away(s->k[j * D + d] / w->k_scale[j]));
            kv->V[(pos * Hkv + j) * D + d] = _clamp8(_round_away(s->v[j * D + d] / w->v_scale[j]));
        }
    TR_LA(kvq, ts3); TR_LK(q8_c, q8_n, ts3, (H + 2 * Hkv) * D);
    TR_PT(ts4);
    {
        int32_t y[TR_ATTN_MAX_D];
        for (int h = 0; h < H; h++) {
            const int j = h / g;
            if (tr_attention_head(s->q8 + h * D, kv->K, kv->V, Hkv, j, D, pos + 1, w->score_mult[h], y)) return -2;
            const float c255 = w->v_scale[j] / 255.0f;
            for (int d = 0; d < D; d++) s->attn[h * D + d] = (float)y[d] * c255;
        }
    }
    TR_LA(attn, ts4);
    TR_PT(ts5);
    _linear(&w->Wo, s->attn, hid, qd, s->x8, s->acc, s->sbuf, s->tmp);
    TR_PT(tr0);
    for (int i = 0; i < hid; i++) x[i] = x[i] + s->tmp[i];
    TR_LK(res_c, res_n, tr0, hid);
    TR_LA(o, ts5);

    // feed-forward block
    TR_PT(ts6);
    _rms(x, &w->ln2, hid, s->x8, s->y16, s->sbuf, s->xn);
    TR_LA(rms2, ts6);
    TR_PT(ts7);
    {
        float xs = _quant_dyn(s->xn, hid, s->x8);
        _matmul(&w->Wg, s->x8, s->acc, ffn, hid); _dequant(&w->Wg, s->acc, xs, ffn, s->sbuf, s->gate);
        _matmul(&w->Wu, s->x8, s->acc, ffn, hid); _dequant(&w->Wu, s->acc, xs, ffn, s->sbuf, s->up);
    }
    TR_LA(gu, ts7);
    TR_PT(ts8);
    TR_PT(tw0);
    for (int i = 0; i < ffn; i++) s->g8[i] = _clamp8(_round_away(s->gate[i] * 16.0f));
    float us = _quant_dyn(s->up, ffn, s->u8);
    TR_LK(sw_c, sw_n, tw0, 0);
    int e = tr_swiglu_row(s->g8, s->u8, s->y16, ffn);
    if (e < -100) return -3;
    TR_PT(tw1);
    const float p2 = _pow2(-e);
    for (int i = 0; i < ffn; i++) s->up[i] = ((float)s->y16[i] * us) * p2;      // ffn_h, reusing the up buffer
    TR_LK(sw_c, sw_n, tw1, ffn);
    TR_LA(swiglu, ts8);
    TR_PT(ts9);
    _linear(&w->Wd, s->up, hid, ffn, s->x8, s->acc, s->sbuf, s->tmp);
    TR_PT(tr1);
    for (int i = 0; i < hid; i++) x[i] = x[i] + s->tmp[i];
    TR_LK(res_c, res_n, tr1, hid);
    TR_LA(down, ts9);
    return 0;
}

#ifdef TR_PROFILE
float tr_prof_quant_dyn(const float *v, int n, int8_t *q) { return _quant_dyn(v, n, q); }
void  tr_prof_dequant(const TrMat *m, const int32_t *acc, float xs, int rows, float *sbuf, float *out) { _dequant(m, acc, xs, rows, sbuf, out); }
void  tr_prof_rms(const float *x, const TrVec *gamma, int n, int8_t *x8, int16_t *y16, float *sbuf, float *xn) { _rms(x, gamma, n, x8, y16, sbuf, xn); }
void  tr_prof_rope(float *x, int heads, int D, const float *cos, const float *sin) { _rope(x, heads, D, cos, sin); }
#endif

void tr_llama_embed(const TrLlamaHead *hd, int hidden, int token, float *x, uint16_t *buf)
{
    load_from_ddr((volatile unsigned int *)buf, (volatile unsigned int)(hd->embed + (uint32_t)token * (uint32_t)hidden * 2u), hidden / 2, 0);
    for (int i = 0; i < hidden; i++) {
        union { uint32_t u; float f; } c;
        c.u = (uint32_t)buf[i] << 16;
        x[i] = c.f;
    }
}

int tr_llama_head(const TrLlamaCfg *c, const TrLlamaHead *hd, TrLlamaScratch *s, const float *x, float *logits_out)
{
    const int hid = c->hidden;
    int best = 0;
    float best_v = 0.0f;
    _rms(x, &hd->final_norm, hid, s->x8, s->y16, s->sbuf, s->xn);
    float xs = _quant_dyn(s->xn, hid, s->x8);
    for (int r0 = 0; r0 < hd->vocab; r0 += hid) {
        const int rows = hd->vocab - r0 < hid ? hd->vocab - r0 : hid;
        tr_matmul_hw_raw_ddr(hd->lm_w + (uint32_t)r0 * (uint32_t)hid, s->x8, s->acc, rows, hid);
        for (int i0 = 0; i0 < rows; i0 += TR_LLAMA_SBUF) {
            const int n = rows - i0 < TR_LLAMA_SBUF ? rows - i0 : TR_LLAMA_SBUF;
            const float *sc = _vec(&hd->lm_s, r0 + i0, n, s->sbuf);
            for (int i = 0; i < n; i++) {
                float v = ((float)s->acc[i0 + i] * xs) * sc[i];
                if (logits_out) logits_out[r0 + i0 + i] = v;
                if ((r0 + i0 + i == 0) || v > best_v) { best_v = v; best = r0 + i0 + i; }
            }
        }
    }
    return best;
}
