#include <ddp23_libs.h>
#include <tr_tensor.h>
#include "weights.h"

#define MAX_N 2048

static int16_t out[MAX_N];

int main(void)
{
    int r, i, off = 0, pass = 0, fail = 0;

    bm_printf("\n=== LLAMA RMSNORM TEST ===\n");
    tr_tensor_init();

    for (r = 0; r < RMS_ROWS; r++) {
        int n = rms_len[r], bad = 0, first = -1;

        if (tr_rmsnorm_row(rms_x_in + off, out, n) != 0) {
            bm_printf("  FAIL  row %d (n=%d): rejected\n", r, n);
            fail++;
            off += n;
            continue;
        }
        for (i = 0; i < n; i++) {
            if (out[i] != rms_expected[off + i]) {
                if (first < 0) first = i;
                bad++;
            }
        }
        if (bad == 0) {
            bm_printf("  PASS  row %d (n=%d)\n", r, n);
            pass++;
        } else {
            bm_printf("  FAIL  row %d (n=%d): %d mismatches, first at %d: got=%d exp=%d\n",
                      r, n, bad, first, (int)out[first], (int)rms_expected[off + first]);
            fail++;
        }
        off += n;
    }

    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", pass, fail);
    bm_printf("=== LLAMA RMSNORM TEST FINISH ===\n");

    sim_finish();
    return 0;
}
