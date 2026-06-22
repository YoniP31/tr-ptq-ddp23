#include <ddp23_libs.h>
#include <tr_tensor.h>
#include "weights.h"

// Flat row-major activation buffer: x[s * VIT_DIM + d] = token s, dim d.
static int8_t x[VIT_SEQ_LEN * VIT_DIM];

static int g_pass = 0, g_fail = 0;

static void check_tok(int tok)
{
    int ok = 1;
    for (int d = 0; d < VIT_DIM; d++) {
        int diff = (int)x[tok * VIT_DIM + d] - (int)expected_output[tok][d];
        if (diff < -4 || diff > 4) { ok = 0; break; }
    }
    if (ok) {
        bm_printf("  PASS  tok %d\n", tok);
        g_pass++;
    } else {
        bm_printf("  FAIL  tok %d\n", tok);
        for (int d = 0; d < VIT_DIM; d++) {
            int diff = (int)x[tok * VIT_DIM + d] - (int)expected_output[tok][d];
            if (diff < -4 || diff > 4)
                bm_printf("    elem[%d]: got=%d exp=%d diff=%d\n",
                          d, (int)x[tok * VIT_DIM + d],
                          (int)expected_output[tok][d], diff);
        }
        g_fail++;
    }
}

int main(void)
{
    bm_printf("\n=== MULTI BLOCK TEST (%d layers) ===\n", VIT_N_LAYERS);
    tr_tensor_init();

    int s, d;

    // Load input tokens into flat buffer.
    for (s = 0; s < VIT_SEQ_LEN; s++)
        for (d = 0; d < VIT_DIM; d++)
            x[s * VIT_DIM + d] = x_in[s][d];

    // Shared quantization config (all layers use the same scales in this test).
    TrVitBlockCfg cfg = {
        .seq_len       = VIT_SEQ_LEN,
        .dim           = VIT_DIM,
        .n_heads       = VIT_N_HEADS,
        .ffn_dim       = VIT_FFN_DIM,
        .proj_mult     = PROJ_MULT,     .proj_shift     = PROJ_SHIFT,
        .score_mult    = SCORE_MULT,    .score_shift    = SCORE_SHIFT,
        .attn_mult     = ATTN_MULT,     .attn_shift     = ATTN_SHIFT,
        .oproj_mult    = OPROJ_MULT,    .oproj_shift    = OPROJ_SHIFT,
        .ffn_gate_mult = FFN_GATE_MULT, .ffn_gate_shift = FFN_GATE_SHIFT,
        .ffn_down_mult = FFN_DOWN_MULT, .ffn_down_shift = FFN_DOWN_SHIFT,
    };

    // ── Layer 0 ──────────────────────────────────────────────────────────────
    bm_printf("[BLOCK 0] Running layer 0...\n");
    tr_vit_block(x,
                 (const int8_t *)W_Q_0,    (const int8_t *)W_K_0,
                 (const int8_t *)W_V_0,    (const int8_t *)W_O_0,
                 (const int8_t *)W_gate_0, (const int8_t *)W_down_0,
                 &cfg);

    // ── Layer 1 ──────────────────────────────────────────────────────────────
    bm_printf("[BLOCK 1] Running layer 1...\n");
    tr_vit_block(x,
                 (const int8_t *)W_Q_1,    (const int8_t *)W_K_1,
                 (const int8_t *)W_V_1,    (const int8_t *)W_O_1,
                 (const int8_t *)W_gate_1, (const int8_t *)W_down_1,
                 &cfg);

    // ── Print outputs ─────────────────────────────────────────────────────────
    bm_printf("[OUTPUT] Final token outputs after %d blocks:\n", VIT_N_LAYERS);
    for (s = 0; s < VIT_SEQ_LEN; s++) {
        bm_printf("[OUT] tok %d:", s);
        for (d = 0; d < VIT_DIM; d++)
            bm_printf(" %d", (int)x[s * VIT_DIM + d]);
        bm_printf("\n");
    }

    // ── Check against reference ───────────────────────────────────────────────
    bm_printf("\n[CHECK] Comparing against reference (tol +-4):\n");
    for (s = 0; s < VIT_SEQ_LEN; s++)
        check_tok(s);

    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", g_pass, g_fail);
    bm_printf("=== MULTI BLOCK TEST FINISH ===\n");

    sim_finish();
    return 0;
}
