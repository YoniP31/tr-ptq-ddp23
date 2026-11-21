#include <ddp23_libs.h>
#include <tr_tensor.h>
#include <tr_llama.h>
#include <ddr_lib.h>

/*
 * Cycle counts of the Llama firmware building blocks on the SoC (RTL simulation), for the inference-time estimate.
 * Nothing here changes the library or the hardware: the app calls the library functions and reads the core's cycle counter
 * (CSR 0x780) around each call. Build with INCDIR="-DCY_SECTION=<n>" to select one section (a section must fit the 10 M-cycle
 * testbench timeout), and with -DTR_PROFILE to also print the library's region timers (tr_tensor.h, tr_llama.h).
 *   1  streaming matmul, weights in TCM        2  streaming matmul, weights in DDR (load_from_ddr)
 *   3  VPU operators: RMSNorm row, SwiGLU row, softmax tile
 *   4  integer attention, one head of one query row (D = 64), contexts 256 and 1024
 *   5  integer attention, D = 128
 *   6  CPU soft-float kernels of the layer at full sizes
 * Every figure is printed as "CY <name> <param...> total=<cycles>" per call; repeated calls show the spread.
 */
#ifndef CY_SECTION
#define CY_SECTION 1
#endif
#ifndef CY_REP
#define CY_REP 3
#endif

static inline uint32_t cyc(void) { uint32_t c; __asm__ volatile ("csrr %0, 0x780" : "=r"(c) : : "memory"); return c; }

#ifdef TR_PROFILE
static void prof_print(void)
{
    bm_printf("    prof mm: calls=%u fires=%u tiles=%u x=%u pack=%u ddr=%u wait=%u read=%u\n",
              tr_prof.mm_calls, tr_prof.mm_fires, tr_prof.mm_tiles, tr_prof.mm_x, tr_prof.mm_pack, tr_prof.mm_ddr, tr_prof.mm_wait, tr_prof.mm_read);
    bm_printf("    prof vpu: cmds=%u stage=%u wait=%u read=%u\n", tr_prof.vpu_cmds, tr_prof.vpu_stage, tr_prof.vpu_wait, tr_prof.vpu_read);
    bm_printf("    prof attn: score=%u codes=%u tiles=%u combine=%u pv=%u\n",
              tr_prof.at_score, tr_prof.at_codes, tr_prof.at_tiles, tr_prof.at_combine, tr_prof.at_pv);
    bm_printf("    prof cpu: qd=%u/%u dq=%u/%u vec=%u/%u gm=%u/%u corr=%u/%u rope=%u/%u\n",
              tr_lprof.qd_c, tr_lprof.qd_n, tr_lprof.dq_c, tr_lprof.dq_n, tr_lprof.vec_c, tr_lprof.vec_n,
              tr_lprof.gm_c, tr_lprof.gm_n, tr_lprof.corr_c, tr_lprof.corr_n, tr_lprof.rope_c, tr_lprof.rope_n);
}
#define PROF_RESET() (tr_prof_reset(), tr_lprof_reset())
#define PROF_PRINT() prof_print()
#else
#define PROF_RESET()
#define PROF_PRINT()
#endif

// ---------------------------------------------------------------------------------------------------------------- matmul
#if CY_SECTION == 1 || CY_SECTION == 2
#define A_BYTES (32 * 1024)
static int8_t  A[A_BYTES] __attribute__((aligned(16)));
static int8_t  X[8192] __attribute__((aligned(16)));
static int32_t ACC[64];

static void mm_case(int rows, int cols)
{
    for (int r = 0; r < CY_REP; r++) {
        PROF_RESET();
        uint32_t t0 = cyc();
#if CY_SECTION == 1
        tr_matmul_hw_raw(A, X, ACC, rows, cols);
#else
        tr_matmul_hw_raw_ddr(0x0, X, ACC, rows, cols);
#endif
        uint32_t t = cyc() - t0;
        bm_printf("CY mm_%s rows=%d cols=%d tiles=%d total=%u acc0=%d\n", CY_SECTION == 1 ? "tcm" : "ddr",
                  rows, cols, (rows / 4) * (cols / 8), t, (int)ACC[0]);
        PROF_PRINT();
    }
}
#endif

// ---------------------------------------------------------------------------------------------------------------- VPU
#if CY_SECTION == 3
static int8_t  G[8192], U[8192];
static int16_t Y[8192];
#endif

// ---------------------------------------------------------------------------------------------------------------- attention
#if CY_SECTION == 4 || CY_SECTION == 5
#define AT_D (CY_SECTION == 4 ? 64 : 128)
#define AT_N 1024
static int8_t  KV[(AT_N + 8) * AT_D] __attribute__((aligned(16)));   // K and V share one buffer (timing does not depend on the values)
static int8_t  Q8[AT_D];
static int32_t YA[AT_D];

static void at_case(int n)
{
    for (int r = 0; r < CY_REP; r++) {
        PROF_RESET();
        uint32_t t0 = cyc();
        int rc = tr_attention_head(Q8, KV, KV, 1, 0, AT_D, n, 1 << 18, YA);
        uint32_t t = cyc() - t0;
        bm_printf("CY attn_head D=%d n=%d total=%u rc=%d y0=%d\n", AT_D, n, t, rc, (int)YA[0]);
        PROF_PRINT();
    }
}
#endif

// ---------------------------------------------------------------------------------------------------------------- CPU kernels
#if CY_SECTION == 6
static float   F[8192], F2[8192], GAM[4096], CS[128], SN[128];
static int8_t  Q[8192];
static int16_t Y16[4096];
static int32_t AC[4096];
static float   SBUF[TR_LLAMA_SBUF];
#endif

int main(void)
{
    bm_printf("\n=== LLAMA CYCLES TEST (section %d, %s) ===\n", CY_SECTION,
#ifdef TR_PROFILE
              "profile build"
#else
              "plain build"
#endif
    );
    ENABLE_CYCLE_COUNT;
    tr_tensor_init();
    { uint32_t a = cyc(), b = cyc(); bm_printf("CY counter_read_overhead total=%u\n", b - a); }

#if CY_SECTION == 1 || CY_SECTION == 2
#if CY_SECTION == 2
    init_ddr();
#endif
    for (int i = 0; i < A_BYTES; i++) A[i] = (int8_t)(((i * 131 + (i >> 7) * 37) % 255) - 127);
    for (int i = 0; i < 8192; i++) X[i] = (int8_t)(((i * 29 + 11) % 255) - 127);
    mm_case(4, 8);          // one 4x8 weight tile
    mm_case(4, 896);        // one full fire (112 contraction tiles)
    mm_case(4, 2048);
    mm_case(16, 2048);
    mm_case(4, 8192);
#endif

#if CY_SECTION == 3
    for (int i = 0; i < 8192; i++) { G[i] = (int8_t)(((i * 37 + 5) % 255) - 127); U[i] = (int8_t)(((i * 53 + 17) % 255) - 127); }
    for (int r = 0; r < CY_REP; r++) {
        int n = 2048;
        PROF_RESET(); uint32_t t0 = cyc(); tr_rmsnorm_row(G, Y, n); uint32_t t = cyc() - t0;
        bm_printf("CY rmsnorm_row n=%d tiles=%d total=%u y0=%d\n", n, n / 8, t, (int)Y[0]); PROF_PRINT();
    }
    for (int r = 0; r < CY_REP; r++) {
        int n = 4096;
        PROF_RESET(); uint32_t t0 = cyc(); tr_rmsnorm_row(G, Y, n); uint32_t t = cyc() - t0;
        bm_printf("CY rmsnorm_row n=%d tiles=%d total=%u y0=%d\n", n, n / 8, t, (int)Y[0]); PROF_PRINT();
    }
    for (int r = 0; r < CY_REP; r++) {
        int n = 64;
        PROF_RESET(); uint32_t t0 = cyc(); tr_rmsnorm_row(G, Y, n); uint32_t t = cyc() - t0;
        bm_printf("CY rmsnorm_row n=%d tiles=%d total=%u y0=%d\n", n, n / 8, t, (int)Y[0]); PROF_PRINT();
    }
    for (int r = 0; r < CY_REP; r++) {
        int n = 8192;
        PROF_RESET(); uint32_t t0 = cyc(); int e = tr_swiglu_row(G, U, Y, n); uint32_t t = cyc() - t0;
        bm_printf("CY swiglu_row n=%d groups=%d total=%u e=%d\n", n, n / 8, t, e); PROF_PRINT();
    }
    for (int r = 0; r < CY_REP; r++) {
        int n = 64;
        PROF_RESET(); uint32_t t0 = cyc(); int e = tr_swiglu_row(G, U, Y, n); uint32_t t = cyc() - t0;
        bm_printf("CY swiglu_row n=%d groups=%d total=%u e=%d\n", n, n / 8, t, e); PROF_PRINT();
    }
    {
        uint8_t p[8]; int8_t z;
        PROF_RESET(); uint32_t t0 = cyc();
        for (int k = 0; k < 64; k++) tr_softmax_tile(G + 8 * k, p, &z);
        uint32_t t = cyc() - t0;
        bm_printf("CY softmax_tile calls=64 total=%u z=%d\n", t, (int)z); PROF_PRINT();
    }
#endif

#if CY_SECTION == 4 || CY_SECTION == 5
    for (int i = 0; i < (AT_N + 8) * AT_D; i++) KV[i] = (int8_t)(((i * 77 + 3) % 255) - 127);
    for (int i = 0; i < AT_D; i++) Q8[i] = (int8_t)(((i * 41 + 9) % 255) - 127);
    at_case(256);
    at_case(1024);
#endif

#if CY_SECTION == 6
    for (int i = 0; i < 8192; i++) { F[i] = (float)((i * 37) % 201 - 100) * 0.013f; F2[i] = (float)((i * 11) % 97 - 48) * 0.007f; }
    for (int i = 0; i < 4096; i++) { GAM[i] = 1.0f + (float)(i % 13) * 0.01f; AC[i] = (i * 7919) % 20001 - 10000; }
    for (int i = 0; i < 128; i++) { CS[i] = 0.5f + (float)i * 0.003f; SN[i] = 0.4f - (float)i * 0.002f; }
    for (int n = 2048; n <= 8192; n *= 4)
        for (int r = 0; r < CY_REP; r++) {
            PROF_RESET(); uint32_t t0 = cyc(); float s = tr_prof_quant_dyn(F, n, Q); uint32_t t = cyc() - t0;
            bm_printf("CY quant_dyn n=%d total=%u q0=%d s_ok=%d\n", n, t, (int)Q[0], s > 0.0f);
        }
    {
        TrMat m = { 0, 0, { GAM, 0 } };                      // scales in TCM
        for (int r = 0; r < CY_REP; r++) {
            PROF_RESET(); uint32_t t0 = cyc(); tr_prof_dequant(&m, AC, 0.01f, 4096, SBUF, F2); uint32_t t = cyc() - t0;
            bm_printf("CY dequant_tcm rows=4096 total=%u\n", t);
        }
    }
    {
        TrVec g = { GAM, 0 };
        for (int n = 2048; n <= 4096; n += 1024)             // 3072: the non-power-of-two row of the 3B
            for (int r = 0; r < CY_REP; r++) {
                PROF_RESET(); uint32_t t0 = cyc(); tr_prof_rms(F, &g, n, Q, Y16, SBUF, F2); uint32_t t = cyc() - t0;
                bm_printf("CY rms_full_tcm n=%d total=%u\n", n, t); PROF_PRINT();
            }
    }
    for (int r = 0; r < CY_REP; r++) {
        PROF_RESET(); uint32_t t0 = cyc(); tr_prof_rope(F, 32, 64, CS, SN); uint32_t t = cyc() - t0;
        bm_printf("CY rope heads=32 D=64 elems=2048 total=%u\n", t);
    }
    for (int r = 0; r < CY_REP; r++) {
        PROF_RESET(); uint32_t t0 = cyc(); tr_prof_rope(F, 8, 128, CS, SN); uint32_t t = cyc() - t0;
        bm_printf("CY rope heads=8 D=128 elems=1024 total=%u\n", t);
    }
    for (int r = 0; r < CY_REP; r++) {                     // residual add, the same statement as tr_llama_layer
        uint32_t t0 = cyc();
        for (int i = 0; i < 2048; i++) F[i] = F[i] + F2[i];
        uint32_t t = cyc() - t0;
        bm_printf("CY residual n=2048 total=%u\n", t);
    }
#endif

    bm_printf("CY mm_timeouts=%u\n", (unsigned)tr_mm_timeout_count);
    bm_printf("=== LLAMA CYCLES TEST FINISH ===\n");
    sim_finish();
    return 0;
}
