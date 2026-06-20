#include <ddp23_libs.h>

// ─── XBOX TCM address helpers ─────────────────────────────────────────────────
#define XBOX_TCM_BASE_ADDR  0x00200000
#define XBOX_TCM_ADDR(mem, line, word) \
    (XBOX_TCM_BASE_ADDR + (mem)*1024*32 + (line)*32 + (word)*4)

// ─── XLR2 (xbox_xlr_trsoc) memory layout ─────────────────────────────────────
//
//   MEM0 line 4  : a_mat[4][8]  — INT8 matrix tile, row-major
//   MEM0 line 5  : b_vec[8] (bytes 0-7) | c_vec[4×INT32] (bytes 8-23)
//   MEM0 line 6  : ext_sram_b[8] (bytes 0-7)
//   MEM1 line 4  : vpu_data_out[8] — result written by HW
//   MEM1 line 5  : word 0 write → trigger | word 1 = HW cycle count | word 7 = done
//
// host_regs (write via XBOX APB before triggering):
//   reg 0 : CMD       (0x01=Softmax, 0x02=GELU, 0x03=RMSNorm)
//   reg 2 : REQ_MULT  (INT32 requantizer multiplier)
//   reg 3 : REQ_SHIFT (6-bit requantizer shift)

#define TRSOC_AMAT_BASE  ((volatile signed char *) XBOX_TCM_ADDR(0, 4, 0))
#define TRSOC_BVEC_BASE  ((volatile signed char *) XBOX_TCM_ADDR(0, 5, 0))
#define TRSOC_CVEC_BASE  ((volatile signed int  *) XBOX_TCM_ADDR(0, 5, 2))
#define TRSOC_SRAMB_BASE ((volatile signed char *) XBOX_TCM_ADDR(0, 6, 0))
#define TRSOC_RESULT     ((volatile signed char *) XBOX_TCM_ADDR(1, 4, 0))
#define TRSOC_TRIGGER    ((volatile unsigned int *) XBOX_TCM_ADDR(1, 5, 0))
#define TRSOC_CYCLES     ((volatile unsigned int *) XBOX_TCM_ADDR(1, 5, 1))
#define TRSOC_DONE       ((volatile unsigned int *) XBOX_TCM_ADDR(1, 5, 7))

// XBOX APB host_regs: flat 32-register file at 0x1A400000 (from xbox.sv)
// All XLRs share the same register file; reg index = bits [6:2] of APB addr.
// reg 0 = 0x1A400000, reg 1 = 0x1A400004, etc.
#define XBOX_APB_BASE    0x1A400000
#define XBOX_REG(reg) \
    ((volatile unsigned int *)(XBOX_APB_BASE + (reg)*4))

#define XLR2_CMD       XBOX_REG(0)   // host_regs[0] → CMD
#define XLR2_REQ_MULT  XBOX_REG(2)   // host_regs[2] → REQ_MULT
#define XLR2_REQ_SHIFT XBOX_REG(3)   // host_regs[3] → REQ_SHIFT

#define M 4
#define N 8

// ─── Fixed-point helpers (Q4.4) ──────────────────────────────────────────────
#define FLOAT_TO_Q44(x)  ((signed char)((x) * 16.0f))
#define Q44_TO_FLOAT(x)  ((float)(x) / 16.0f)

// ─── Run one full operation through XLR2 ─────────────────────────────────────
// a_mat: M×N INT8 (row-major), b_vec: N INT8, c_vec: M INT32 bias
// ext_sram_b: N INT8 (for softmax/rmsnorm this can be zeros)
// cmd: 0x01=Softmax 0x02=GELU 0x03=RMSNorm
// req_mult / req_shift: requantizer parameters
static void trsoc_run(signed char a_mat[M][N],
                      signed char b_vec[N],
                      signed int  c_vec[M],
                      signed char ext_sram_b[N],
                      unsigned int cmd,
                      unsigned int req_mult,
                      unsigned int req_shift)
{
    // 1. Clear done flag
    *TRSOC_DONE = 0;

    // 2. Write host_regs (CMD, REQ_MULT, REQ_SHIFT)
    *XLR2_CMD       = cmd;
    *XLR2_REQ_MULT  = req_mult;
    *XLR2_REQ_SHIFT = req_shift;

    // 3. Write a_mat to MEM0 line 4 (row-major, byte by byte)
    for (int i = 0; i < M; i++)
        for (int j = 0; j < N; j++)
            TRSOC_AMAT_BASE[i * N + j] = a_mat[i][j];

    // 4. Write b_vec to MEM0 line 5 words 0-1
    for (int j = 0; j < N; j++)
        TRSOC_BVEC_BASE[j] = b_vec[j];

    // 5. Write c_vec to MEM0 line 5 words 2-5 (INT32)
    for (int i = 0; i < M; i++)
        TRSOC_CVEC_BASE[i] = c_vec[i];

    // 6. Write ext_sram_b to MEM0 line 6
    for (int j = 0; j < N; j++)
        TRSOC_SRAMB_BASE[j] = ext_sram_b[j];

    // 7. Trigger (write to MEM1 line 5 word 0)
    *TRSOC_TRIGGER = 1;

    // 8. Poll done
    volatile unsigned int done = 0;
    while (!done) done = *TRSOC_DONE;
}

// ─── Print result vector ──────────────────────────────────────────────────────
static void print_result(const char *label) {
    bm_printf("%s: ", label);
    for (int i = 0; i < M; i++)    // VPU produces M lanes for linear ops
        bm_printf("%4d ", (int)TRSOC_RESULT[i]);
    bm_printf("  [HW cycles: %d]\n", (int)*TRSOC_CYCLES);
}

// ─── Main ─────────────────────────────────────────────────────────────────────
int main() {
    bm_printf("\n=== TRSOC TEST START ===\n");

    // Requantizer pass-through: mult=1, shift=0  →  INT32 acc passes unchanged to VPU
    unsigned int REQ_MULT  = 1;
    unsigned int REQ_SHIFT = 0;

    // Zero matrices (not used for pure nonlinear ops, but required by interface)
    signed char  a_zero[M][N] = {0};
    signed char  b_zero[N]    = {0};
    signed char  b_zero8[N]   = {0};

    // ── Test 1: GELU ─────────────────────────────────────────────
    // Inputs via c_vec (passed through requantizer 1:1 to VPU):
    //   {16 (1.0), -16 (-1.0), 0 (0.0), 32 (2.0)} in Q4.4
    // Expected: GELU(1.0)≈0.84, GELU(-1.0)≈-0.16, GELU(0)=0, GELU(2.0)≈1.95
    bm_printf("\n[TEST 1] GELU\n");
    signed int c_gelu[M] = {16, -16, 0, 32};
    trsoc_run(a_zero, b_zero, c_gelu, b_zero8, 0x02, REQ_MULT, REQ_SHIFT);
    print_result("  GELU out (Q4.4)");

    // ── Test 2: Softmax ──────────────────────────────────────────
    // Inputs: {10, 20, 30, 40} — max is 40, should produce normalised probs
    // Expected: softmax([10,20,30,40]) ≈ [0.000, 0.000, 0.018, 0.982] in float
    bm_printf("\n[TEST 2] Softmax\n");
    signed int c_softmax[M] = {10, 20, 30, 40};
    trsoc_run(a_zero, b_zero, c_softmax, b_zero8, 0x01, REQ_MULT, REQ_SHIFT);
    print_result("  Softmax out (Q4.4)");

    // ── Test 3: RMSNorm ──────────────────────────────────────────
    // Inputs: {16, -16, 16, -16} — squares all equal, RMS = 16
    // Expected: RMSNorm ≈ {1.0, -1.0, 1.0, -1.0} → Q4.4 {16, -16, 16, -16}
    bm_printf("\n[TEST 3] RMSNorm\n");
    signed int c_rmsnorm[M] = {16, -16, 16, -16};
    trsoc_run(a_zero, b_zero, c_rmsnorm, b_zero8, 0x03, REQ_MULT, REQ_SHIFT);
    print_result("  RMSNorm out (Q4.4)");

    // ── Test 4: Linear matmul + GELU (full pipeline) ─────────────
    // Use a simple identity-like matrix so result is predictable:
    //   a_mat = identity (scaled), b_vec = all zeros, c_vec = {10, -5, 0, 25}
    // dot result = c_vec → requantize(1:1) → GELU
    bm_printf("\n[TEST 4] Linear (dot+requant) + GELU\n");
    signed char a_id[M][N] = {0};   // zero weight matrix
    signed int  c_lin[M]   = {10, -5, 0, 25};
    trsoc_run(a_id, b_zero, c_lin, b_zero8, 0x02, REQ_MULT, REQ_SHIFT);
    print_result("  Linear+GELU out (Q4.4)");

    bm_printf("\n=== TRSOC TEST FINISH ===\n");

    sim_finish();
    return 0;
}