#include <ddp23_libs.h>
#include <tr_tensor.h>
#include "weights.h"

static int8_t out[RMS_N_GROUPS][RMS_N];

static int g_pass = 0, g_fail = 0;

static void check_group(int g)
{
    int ok = 1, d;
    for (d = 0; d < RMS_N; d++) {
        if (out[g][d] != rms_expected[g][d]) { ok = 0; break; }
    }
    if (ok) {
        bm_printf("  PASS  group %d\n", g);
        g_pass++;
    } else {
        bm_printf("  FAIL  group %d\n", g);
        for (d = 0; d < RMS_N; d++) {
            if (out[g][d] != rms_expected[g][d])
                bm_printf("    elem[%d]: got=%d exp=%d\n",
                          d, (int)out[g][d], (int)rms_expected[g][d]);
        }
        g_fail++;
    }
}

int main(void)
{
    bm_printf("\n=== RMSNORM TEST ===\n");
    tr_tensor_init();

    int g, d;

    bm_printf("[RMS] Running tr_rmsnorm on %d groups of %d elements...\n",
              RMS_N_GROUPS, RMS_N);
    for (g = 0; g < RMS_N_GROUPS; g++)
        tr_rmsnorm(rms_x_in[g], out[g], RMS_N);

    bm_printf("[OUTPUT] RMSNorm outputs:\n");
    for (g = 0; g < RMS_N_GROUPS; g++) {
        bm_printf("[OUT] tok %d:", g);
        for (d = 0; d < RMS_N; d++)
            bm_printf(" %d", (int)out[g][d]);
        bm_printf("\n");
    }

    bm_printf("\n[CHECK] Comparing against reference (exact match):\n");
    for (g = 0; g < RMS_N_GROUPS; g++)
        check_group(g);

    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", g_pass, g_fail);
    bm_printf("=== RMSNORM TEST FINISH ===\n");

    sim_finish();
    return 0;
}