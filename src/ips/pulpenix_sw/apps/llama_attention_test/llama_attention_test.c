#include <ddp23_libs.h>
#include <tr_tensor.h>
#include "weights.h"

static int8_t out[AT_NQ][AT_H][AT_D];

int main(void)
{
    int i, h, d, pass = 0, fail = 0;
    TrAttnCfg cfg = { AT_H, AT_HKV, AT_D, at_score_mult, &at_out_mult[0][0], AT_OUT_SHIFT };

    bm_printf("\n=== LLAMA ATTENTION (MULTI-HEAD) TEST ===\n");
    tr_tensor_init();

    if (tr_attention(&cfg, &at_q[0][0][0], &at_k[0][0][0], &at_v[0][0][0], AT_POS0, AT_NQ, &out[0][0][0]) != 0)
        bm_printf("  tr_attention rejected the configuration\n");

    for (i = 0; i < AT_NQ; i++) {
        for (h = 0; h < AT_H; h++) {
            int bad = 0;
            for (d = 0; d < AT_D; d++) if (out[i][h][d] != at_out_exp[i][h][d]) bad++;
            if (bad == 0) { bm_printf("  PASS  row %d head %d\n", i, h); pass++; }
            else {
                bm_printf("  FAIL  row %d head %d: %d of %d differ, out[0] got=%d exp=%d\n",
                          i, h, bad, AT_D, (int)out[i][h][0], (int)at_out_exp[i][h][0]);
                fail++;
            }
        }
    }

    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", pass, fail);
    bm_printf("=== LLAMA ATTENTION (MULTI-HEAD) TEST FINISH ===\n");

    sim_finish();
    return 0;
}
