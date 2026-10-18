#include <ddp23_libs.h>
#include <tr_tensor.h>

// Raw-accumulator matmul (tr_matmul_hw_raw) against a plain int32 reference, including contractions longer than the SRAM holds
// (split into chunks of 896 columns) and more row-tiles than one block.
#define MAXROWS 64
#define MAXCOLS 2048
#define MAXA    (16 * 2048)

static int8_t  A[MAXA];
static int8_t  X[MAXCOLS];
static int32_t hw[MAXROWS], ref[MAXROWS];

static int run_case(const char *name, int rows, int cols)
{
    int bad = 0;
    for (int r = 0; r < rows; r++)
        for (int c = 0; c < cols; c++)
            A[r * cols + c] = (int8_t)(((r * 131 + c * 37 + r * c) % 255) - 127);
    for (int c = 0; c < cols; c++) X[c] = (int8_t)(((c * 29 + 11) % 255) - 127);
    for (int r = 0; r < rows; r++) {
        int32_t a = 0;
        for (int c = 0; c < cols; c++) a += (int32_t)A[r * cols + c] * X[c];
        ref[r] = a;
        hw[r]  = 0x7bad7bad;                             // poison
    }
    tr_matmul_hw_raw(A, X, hw, rows, cols);
    for (int r = 0; r < rows; r++) if (hw[r] != ref[r]) bad++;
    if (bad == 0) bm_printf("  PASS  %s (%dx%d)\n", name, rows, cols);
    else          bm_printf("  FAIL  %s (%dx%d): %d rows differ, row0 got=%d exp=%d\n", name, rows, cols, bad, (int)hw[0], (int)ref[0]);
    return bad != 0;
}

int main(void)
{
    int f = 0;
    bm_printf("\n=== MATMUL RAW TEST ===\n");
    f += run_case("single tile",       4,    8);
    f += run_case("8x16",              8,   16);
    f += run_case("48x192",           48,  192);
    f += run_case("many row-tiles",   64,  128);
    f += run_case("chunked K (1024)",  8, 1024);
    f += run_case("chunked K (2048)", 16, 2048);
    bm_printf("\n=== RESULTS: %d failed ===\n", f);
    bm_printf("=== MATMUL RAW TEST FINISH ===\n");
    sim_finish();
    return 0;
}
