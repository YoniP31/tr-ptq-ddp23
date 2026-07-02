// ─── trsoc_matmul_test ────────────────────────────────────────────────────────
// Validates the hardware streaming matmul (tr_matmul_hw, XBOX CMD=0x04) against
// a self-contained scalar reference, exercising the full path:
//
//   tr_matmul_hw → xbox_xlr_trsoc (stage A/B tiles, fire CMD=0x04)
//                → tr_soc_top_int → tr_matmul_ctrl sequencer
//                → dot_product_engine (MAC array) → requantize_engine
//                → results back to SRAM → read out.
//
// Uses only XBOX TCM + APB (no DDR), so it runs in the plain pulpenix RTL sim.
// Each case builds A/x in TCDM, computes the reference with the identical
// clamp((acc*mult)>>shift) formula, and compares element-for-element.
//
// Shapes chosen to cover the firmware's SRAM blocking logic:
//   T1  8×16   — single block, matches the RTL testbench case
//   T2  48×192 — 12 row-tiles / 24 ctiles → block1 fills MEM0 exactly (10 tiles,
//                240 lines), block2 is a partial (2 tiles): multi-block + remainder
//   T3  8×768  — 96 ctiles (near the 112 limit): wide contraction (down-proj shape)
//   T4  32×192 — non-trivial requant (mult=3, shift=4)

#include <ddp23_libs.h>
#include <tr_tensor.h>

// Buffers sized to the largest *actual* case, not rows_max × cols_max:
//   max rows*cols = 48*192 = 9216  (T2);  max cols = 768 (T3);  max rows = 48.
// (Keeps .bss small enough for the tight FPGA memory map.)
#define MAXROWS  48
#define MAXCOLS  768
#define MAXA   9216   // max rows*cols over all cases

static signed char A[MAXA];
static signed char Xv[MAXCOLS];
static signed char Yhw [MAXROWS];
static signed char Yref[MAXROWS];

// Same requantize formula as the HW requantize_engine_int / tr_tensor.c _quant:
// round-half-up (bias = 1<<(shift-1), 0 when shift==0) then arithmetic shift.
static signed char ref_quant(int acc, int mult, int shift)
{
    int bias = (shift > 0) ? (1 << (shift - 1)) : 0;
    int q = (acc * mult + bias) >> shift;
    if (q >  127) q =  127;
    if (q < -128) q = -128;
    return (signed char)q;
}

static void ref_matmul(int rows, int cols, int mult, int shift)
{
    for (int r = 0; r < rows; r++) {
        int acc = 0;
        for (int c = 0; c < cols; c++)
            acc += (int)A[r * cols + c] * (int)Xv[c];
        Yref[r] = ref_quant(acc, mult, shift);
    }
}

static int run_case(const char *name, int rows, int cols, int mult, int shift)
{
    if (rows * cols > MAXA || cols > MAXCOLS || rows > MAXROWS) {
        bm_printf("  [SKIP] %s: exceeds test buffers\n", name);
        return 1;
    }

    // Small deterministic values (weights -2..2, activations -1..1).
    for (int r = 0; r < rows; r++)
        for (int c = 0; c < cols; c++)
            A[r * cols + c] = (signed char)(((r * 7 + c * 3) % 5) - 2);
    for (int c = 0; c < cols; c++)
        Xv[c] = (signed char)((c % 3) - 1);

    ref_matmul(rows, cols, mult, shift);

    for (int r = 0; r < rows; r++) Yhw[r] = 0x33;   // poison → catches non-writes

    bm_printf("  [%s] firing HW (%dx%d)...\n", name, rows, cols);
    uint32_t to_before = tr_mm_timeout_count;
    tr_matmul_hw((const signed char *)A, (const signed char *)Xv, Yhw,
                 rows, cols, mult, shift);
    bm_printf("  [%s] HW returned (timeouts +%d)\n",
              name, (int)(tr_mm_timeout_count - to_before));

    int fails = 0;
    for (int r = 0; r < rows; r++) {
        if (Yhw[r] != Yref[r]) {
            if (fails < 6)
                bm_printf("  [FAIL] %s row %d: hw=%d ref=%d\n",
                          name, r, (int)Yhw[r], (int)Yref[r]);
            fails++;
        }
    }
    if (!fails)
        bm_printf("  [PASS] %s (%dx%d mult=%d shift=%d)\n", name, rows, cols, mult, shift);
    else
        bm_printf("  === %s: %d/%d ROWS FAILED ===\n", name, fails, rows);
    return fails;
}

int main(void)
{
    // Drain power-up boot-noise from the UART FIFO before real output, so the
    // diagnostic lines below aren't corrupted/dropped by the pyshell.
    for (volatile uint32_t d = 0; d < 3000000u; d++) { }

    bm_printf("\n\n\n=== TRSOC MATMUL_HW TEST START ===\n");
    bm_printf("[live] CPU running, entering tests\n");

    int f = 0;
    f += run_case("T1 8x16  single-block",   8,  16, 1, 0);
    f += run_case("T2 48x192 multi-block",  48, 192, 1, 3);
    f += run_case("T3 8x768 wide-contract",  8, 768, 1, 5);
    f += run_case("T4 32x192 requant",      32, 192, 3, 4);

    bm_printf("\n[live] total HW timeouts = %d\n", (int)tr_mm_timeout_count);
    if (!f) bm_printf("=== ALL MATMUL_HW TESTS PASSED ===\n");
    else    bm_printf("=== MATMUL_HW TESTS FAILED: %d row(s) ===\n", f);

    sim_finish();
    return 0;
}
