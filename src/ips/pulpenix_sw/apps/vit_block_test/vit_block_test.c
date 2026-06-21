#include <ddp23_libs.h>
#include <tr_tensor.h>
#include "weights.h"

// ── Working buffers (stack-allocated; dimensions are all small) ───────────────
static int8_t x[VIT_SEQ_LEN][VIT_DIM];
static int8_t x_norm[VIT_DIM];

static int8_t Q[VIT_SEQ_LEN][VIT_DIM];
static int8_t K[VIT_SEQ_LEN][VIT_DIM];
static int8_t V[VIT_SEQ_LEN][VIT_DIM];

static int8_t head_out[VIT_SEQ_LEN][VIT_DIM];  // concatenated heads

static int8_t ffn_h  [VIT_SEQ_LEN][VIT_FFN_DIM];
static int8_t ffn_out[VIT_SEQ_LEN][VIT_DIM];

static int g_pass = 0, g_fail = 0;

static void check_tok(int tok)
{
    int ok = 1;
    for (int d = 0; d < VIT_DIM; d++) {
        int diff = (int)x[tok][d] - (int)expected_output[tok][d];
        if (diff < -4 || diff > 4) { ok = 0; break; }
    }
    if (ok) {
        bm_printf("  PASS  tok %d\n", tok);
        g_pass++;
    } else {
        bm_printf("  FAIL  tok %d\n", tok);
        for (int d = 0; d < VIT_DIM; d++) {
            int diff = (int)x[tok][d] - (int)expected_output[tok][d];
            if (diff < -4 || diff > 4)
                bm_printf("    elem[%d]: got=%d exp=%d diff=%d\n",
                          d, (int)x[tok][d], (int)expected_output[tok][d], diff);
        }
        g_fail++;
    }
}

int main(void)
{
    bm_printf("\n=== VIT BLOCK TEST ===\n");
    tr_tensor_init();

    int s, h, d, t;

    // Initialise working state from test input
    for (s = 0; s < VIT_SEQ_LEN; s++)
        for (d = 0; d < VIT_DIM; d++)
            x[s][d] = x_in[s][d];

    // ── Pre-attention RMSNorm + Q, K, V projections ──────────────────────────
    bm_printf("[PROJ] Pre-norm + Computing Q, K, V...\n");
    for (s = 0; s < VIT_SEQ_LEN; s++) {
        tr_rmsnorm(x[s], x_norm, VIT_DIM);
        tr_matmul(W_Q, x_norm, Q[s], VIT_DIM, VIT_DIM, PROJ_MULT, PROJ_SHIFT);
        tr_matmul(W_K, x_norm, K[s], VIT_DIM, VIT_DIM, PROJ_MULT, PROJ_SHIFT);
        tr_matmul(W_V, x_norm, V[s], VIT_DIM, VIT_DIM, PROJ_MULT, PROJ_SHIFT);
    }

    // ── Multi-head attention (flash attention) ────────────────────────────────
    bm_printf("[ATTN] Computing multi-head flash attention...\n");
    for (h = 0; h < VIT_N_HEADS; h++) {
        int hb = h * VIT_HEAD_DIM;

        // K_h[SEQ_LEN][HEAD_DIM]: rows from K, columns [hb..hb+HEAD_DIM)
        int8_t K_h  [VIT_SEQ_LEN * VIT_HEAD_DIM];
        // V_h_T[HEAD_DIM][SEQ_LEN]: transposed V slice for this head
        int8_t V_h_T[VIT_HEAD_DIM * VIT_SEQ_LEN];

        for (s = 0; s < VIT_SEQ_LEN; s++)
            for (d = 0; d < VIT_HEAD_DIM; d++) {
                K_h  [s * VIT_HEAD_DIM + d] = K[s][hb + d];
                V_h_T[d * VIT_SEQ_LEN  + s] = V[s][hb + d];
            }

        for (s = 0; s < VIT_SEQ_LEN; s++) {
            int8_t Q_h_s[VIT_HEAD_DIM];
            int8_t out_h[VIT_HEAD_DIM];

            for (d = 0; d < VIT_HEAD_DIM; d++)
                Q_h_s[d] = Q[s][hb + d];

            tr_flash_attn_query(Q_h_s, K_h, V_h_T, out_h,
                                VIT_SEQ_LEN, VIT_HEAD_DIM,
                                SCORE_MULT, SCORE_SHIFT,
                                ATTN_MULT,  ATTN_SHIFT);

            for (d = 0; d < VIT_HEAD_DIM; d++)
                head_out[s][hb + d] = out_h[d];
        }
    }

    // ── Output projection + residual ─────────────────────────────────────────
    bm_printf("[OPROJ] Output projection + residual...\n");
    for (s = 0; s < VIT_SEQ_LEN; s++) {
        int8_t proj[VIT_DIM];
        tr_matmul(W_O, head_out[s], proj, VIT_DIM, VIT_DIM,
                  OPROJ_MULT, OPROJ_SHIFT);
        tr_add(x[s], proj, VIT_DIM);
    }

    // ── Pre-FFN RMSNorm + FFN (W_gate → GELU, W_down) + residual ────────────
    bm_printf("[FFN] Pre-norm + FFN block + residual...\n");
    for (s = 0; s < VIT_SEQ_LEN; s++) {
        tr_rmsnorm(x[s], x_norm, VIT_DIM);
        tr_matmul_gelu(W_gate, x_norm, ffn_h[s],   VIT_FFN_DIM, VIT_DIM,
                       FFN_GATE_MULT, FFN_GATE_SHIFT);
        tr_matmul     (W_down, ffn_h[s], ffn_out[s], VIT_DIM, VIT_FFN_DIM,
                       FFN_DOWN_MULT, FFN_DOWN_SHIFT);
        tr_add(x[s], ffn_out[s], VIT_DIM);
    }

    // ── Print outputs and check against reference ─────────────────────────────
    bm_printf("[OUTPUT] Final token outputs:\n");
    for (s = 0; s < VIT_SEQ_LEN; s++) {
        bm_printf("[OUT] tok %d:", s);
        for (d = 0; d < VIT_DIM; d++)
            bm_printf(" %d", (int)x[s][d]);
        bm_printf("\n");
    }

    bm_printf("\n[CHECK] Comparing against reference (tol +-4):\n");
    for (s = 0; s < VIT_SEQ_LEN; s++)
        check_tok(s);

    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", g_pass, g_fail);
    bm_printf("=== VIT BLOCK TEST FINISH ===\n");

    sim_finish();
    return 0;
}