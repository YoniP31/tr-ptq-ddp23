#include <ddp23_libs.h>
#include <tr_tensor.h>
#include "weights.h"

int main(void)
{
    int t, i, bad_tiles = 0, first = -1;

    bm_printf("\n=== LLAMA SOFTMAX TEST ===\n");
    tr_tensor_init();

    for (t = 0; t < SM_TILES; t++) {
        uint8_t p[8];
        int8_t z;
        int ok;

        tr_softmax_tile(sm_x[t], p, &z);
        ok = (z == sm_z_exp[t]);
        for (i = 0; i < 8; i++) if (p[i] != sm_p_exp[t][i]) ok = 0;
        if (!ok) {
            if (first < 0) {
                first = t;
                bm_printf("  first mismatch tile %d: z got=%d exp=%d, p0 got=%d exp=%d\n",
                          t, (int)z, (int)sm_z_exp[t], (int)p[0], (int)sm_p_exp[t][0]);
            }
            bad_tiles++;
        }
    }

    if (bad_tiles == 0) bm_printf("  PASS  %d tiles\n", SM_TILES);
    else                bm_printf("  FAIL  %d of %d tiles\n", bad_tiles, SM_TILES);
    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", bad_tiles == 0, bad_tiles != 0);
    bm_printf("=== LLAMA SOFTMAX TEST FINISH ===\n");

    sim_finish();
    return 0;
}
