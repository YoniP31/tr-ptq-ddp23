#include <ddp23_libs.h>
#include <tr_tensor.h>
#include "weights.h"

#define MAX_N 8192

static int16_t out[MAX_N];

int main(void)
{
    int r, i, off = 0, pass = 0, fail = 0;

    bm_printf("\n=== LLAMA SWIGLU TEST ===\n");
    tr_tensor_init();

    for (r = 0; r < SW_ROWS; r++) {
        int n = sw_len[r];
        int e = tr_swiglu_row(sw_gate + off, sw_up + off, out, n);
        int32_t sum = 0;

        for (i = 0; i < n; i++) sum += (int32_t)(i % 251 + 1) * (int32_t)out[i];
        if (sum == sw_sum_exp[r] && e == sw_e_exp[r]) {
            bm_printf("  PASS  row %d (n=%d, e=%d)\n", r, n, e);
            pass++;
        } else {
            bm_printf("  FAIL  row %d (n=%d): e got=%d exp=%d, checksum got=%d exp=%d\n",
                      r, n, e, (int)sw_e_exp[r], (int)sum, (int)sw_sum_exp[r]);
            fail++;
        }
        off += n;
    }

    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", pass, fail);
    bm_printf("=== LLAMA SWIGLU TEST FINISH ===\n");

    sim_finish();
    return 0;
}
