#include <ddp23_libs.h>
#include <tr_tensor.h>
#include <tr_attn_int.h>
#include "weights.h"

#define MAX_T ((AT_S + 7) / 8)

static int8_t   code[AT_S];
static int32_t  y[AT_D];
static uint8_t  p[MAX_T * 8];
static int8_t   z[MAX_T];
static uint8_t  live[MAX_T];
static uint32_t resc[MAX_T];

int main(void)
{
    int r, d, pass = 0, fail = 0;

    bm_printf("\n=== LLAMA ATTENTION TEST ===\n");
    tr_tensor_init();

    for (r = 0; r < AT_ROWS; r++) {
        int n = at_n[r], bad = 0;

        tr_attn_codes(at_acc[r], n, AT_MULT, code);
        tr_attn_row(code, n, at_v, AT_D, AT_D, y, p, z, live, resc);
        for (d = 0; d < AT_D; d++) if (y[d] != at_y_exp[r][d]) bad++;
        if (bad == 0) {
            bm_printf("  PASS  row %d (n=%d)\n", r, n);
            pass++;
        } else {
            bm_printf("  FAIL  row %d (n=%d): %d of %d outputs differ, y[0] got=%d exp=%d\n",
                      r, n, bad, AT_D, (int)y[0], (int)at_y_exp[r][0]);
            fail++;
        }
    }

    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", pass, fail);
    bm_printf("=== LLAMA ATTENTION TEST FINISH ===\n");

    sim_finish();
    return 0;
}
