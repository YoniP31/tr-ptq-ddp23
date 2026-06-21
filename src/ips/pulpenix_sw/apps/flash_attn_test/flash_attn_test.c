#include <ddp23_libs.h>
#include <tr_tensor.h>
#include "weights.h"

// Output buffer: one row per query token
static int8_t out[FA_SEQ_LEN][FA_HEAD_DIM];

static int g_pass = 0, g_fail = 0;

static void check_tok(int tok)
{
    int ok = 1, d;
    for (d = 0; d < FA_HEAD_DIM; d++) {
        int diff = (int)out[tok][d] - (int)fa_expected[tok][d];
        if (diff < -1 || diff > 1) { ok = 0; break; }
    }
    if (ok) {
        bm_printf("  PASS  tok %d\n", tok);
        g_pass++;
    } else {
        bm_printf("  FAIL  tok %d\n", tok);
        for (d = 0; d < FA_HEAD_DIM; d++) {
            int diff = (int)out[tok][d] - (int)fa_expected[tok][d];
            if (diff < -1 || diff > 1)
                bm_printf("    elem[%d]: got=%d exp=%d diff=%d\n",
                          d, (int)out[tok][d], (int)fa_expected[tok][d], diff);
        }
        g_fail++;
    }
}

int main(void)
{
    bm_printf("\n=== FLASH ATTN TEST ===\n");
    tr_tensor_init();

    int s;

    // V_T is stored as (head_dim, seq_len) row-major in weights.h
    bm_printf("[FLASH] Computing flash attention for each query...\n");
    for (s = 0; s < FA_SEQ_LEN; s++) {
        tr_flash_attn_query(
            fa_Q[s],           // (head_dim,)
            (const int8_t *)fa_K,     // (seq_len, head_dim)
            (const int8_t *)fa_V_T,   // (head_dim, seq_len)
            out[s],            // (head_dim,)
            FA_SEQ_LEN, FA_HEAD_DIM,
            FA_SCORE_MULT, FA_SCORE_SHIFT,
            FA_ATTN_MULT,  FA_ATTN_SHIFT
        );
    }

    bm_printf("[OUTPUT] Flash attention outputs:\n");
    for (s = 0; s < FA_SEQ_LEN; s++) {
        bm_printf("[OUT] tok %d:", s);
        for (int d = 0; d < FA_HEAD_DIM; d++)
            bm_printf(" %d", (int)out[s][d]);
        bm_printf("\n");
    }

    bm_printf("\n[CHECK] Comparing against reference (tol +-1):\n");
    for (s = 0; s < FA_SEQ_LEN; s++)
        check_tok(s);

    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", g_pass, g_fail);
    bm_printf("=== FLASH ATTN TEST FINISH ===\n");

    sim_finish();
    return 0;
}