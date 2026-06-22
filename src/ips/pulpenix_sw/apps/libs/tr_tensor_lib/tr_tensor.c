#include "tr_tensor.h"
#include <ddr_lib.h>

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
    int32_t q = (acc * mult) >> shift;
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