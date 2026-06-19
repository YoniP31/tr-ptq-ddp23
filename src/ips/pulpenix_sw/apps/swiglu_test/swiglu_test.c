#include <ddp23_libs.h>

// ─── XBOX TCM address helpers ─────────────────────────────────────────────────
#define XBOX_TCM_BASE_ADDR  0x00200000
#define XBOX_TCM_ADDR(mem, line, word) \
    (XBOX_TCM_BASE_ADDR + (mem)*1024*32 + (line)*32 + (word)*4)

// Memory layout for xbox_xlr_swiglu (XLR1 / slot 1):
//   MEM0 line 0   : x_in[0..7]   — 8 signed Q4.4 bytes
//   MEM0 line 1   : g_in[0..7]   — 8 signed Q4.4 bytes
//   MEM1 line 0   : y_out[0..7]  — 8 signed Q4.4 bytes (written by HW)
//   MEM1 line 1   : cmd/status
//                     word 0 write → triggers accelerator
//                     word 1 read  → HW cycle count (trigger → done)
//                     word 7 read  → done flag (non-zero = done)

#define SWIGLU_X_BASE   ((volatile signed char *) XBOX_TCM_ADDR(0, 0, 0))
#define SWIGLU_G_BASE   ((volatile signed char *) XBOX_TCM_ADDR(0, 1, 0))
#define SWIGLU_Y_BASE   ((volatile signed char *) XBOX_TCM_ADDR(1, 0, 0))
#define SWIGLU_TRIGGER  ((volatile unsigned int *) XBOX_TCM_ADDR(1, 1, 0))
#define SWIGLU_CYCLES   ((volatile unsigned int *) XBOX_TCM_ADDR(1, 1, 1))
#define SWIGLU_DONE     ((volatile unsigned int *) XBOX_TCM_ADDR(1, 1, 7))

#define N 8

// ─── Fixed-point helpers (Q4.4) ───────────────────────────────────────────────
// 1.0 in Q4.4 = 16, 0.5 = 8, etc.
#define FLOAT_TO_Q44(x)   ((signed char)((x) * 16.0f))
#define Q44_TO_FLOAT(x)   ((float)(x) / 16.0f)

int main() {

    bm_printf("\n--- SWIGLU TEST START ---\n");

    // Test vector: x = [1.0, 0.5, -0.5, 1.5, 0.25, -1.0, 0.75, -0.25] in Q4.4
    //              g = [1.0, 1.0,  1.0, 0.5, 0.5,   1.0, 0.5,   2.0]  in Q4.4
    signed char x_in[N] = {
        FLOAT_TO_Q44( 1.00f), FLOAT_TO_Q44( 0.50f),
        FLOAT_TO_Q44(-0.50f), FLOAT_TO_Q44( 1.50f),
        FLOAT_TO_Q44( 0.25f), FLOAT_TO_Q44(-1.00f),
        FLOAT_TO_Q44( 0.75f), FLOAT_TO_Q44(-0.25f)
    };

    signed char g_in[N] = {
        FLOAT_TO_Q44(1.00f), FLOAT_TO_Q44(1.00f),
        FLOAT_TO_Q44(1.00f), FLOAT_TO_Q44(0.50f),
        FLOAT_TO_Q44(0.50f), FLOAT_TO_Q44(1.00f),
        FLOAT_TO_Q44(0.50f), FLOAT_TO_Q44(2.00f)
    };

    // ── Print inputs ──────────────────────────────────────────────
    bm_printf("x_in  (Q4.4 raw): ");
    for (int i = 0; i < N; i++) bm_printf("%4d ", (int)x_in[i]);
    bm_printf("\n");

    bm_printf("g_in  (Q4.4 raw): ");
    for (int i = 0; i < N; i++) bm_printf("%4d ", (int)g_in[i]);
    bm_printf("\n");

    // ── Clear done flag before writing inputs ─────────────────────
    *SWIGLU_DONE = 0;

    // ── Write x_in to MEM0 line 0 ────────────────────────────────
    for (int i = 0; i < N; i++)
        SWIGLU_X_BASE[i] = x_in[i];

    // ── Write g_in to MEM0 line 1 ────────────────────────────────
    for (int i = 0; i < N; i++)
        SWIGLU_G_BASE[i] = g_in[i];

    // ── Trigger accelerator (write any value to MEM1 line 1 word 0) ──
    bm_printf("Triggering swiglu accelerator...\n");
    *SWIGLU_TRIGGER = 1;

    // ── Poll done flag ────────────────────────────────────────────
    volatile unsigned int done = 0;
    while (!done) done = *SWIGLU_DONE;

    bm_printf("Accelerator done!\n");

    // ── Read and print results ────────────────────────────────────
    bm_printf("y_out (Q4.4 raw): ");
    for (int i = 0; i < N; i++)
        bm_printf("%4d ", (int)SWIGLU_Y_BASE[i]);
    bm_printf("\n");

    bm_printf("HW cycles (trigger->done): %d\n", (int)*SWIGLU_CYCLES);

    bm_printf("--- SWIGLU TEST FINISH ---\n");

    sim_finish();
    return 0;
}
