#include <ddp23_libs.h>
#include <tr_tensor.h>

// Test framework
static int g_pass = 0, g_fail = 0;

static void check_vec(const char *label, const int8_t *got, const int8_t *exp, int n)
{
    int ok = 1, i;
    for (i = 0; i < n; i++)
        if (got[i] != exp[i]) { ok = 0; break; }

    if (ok) {
        bm_printf("  PASS  %s\n", label);
        g_pass++;
    } else {
        bm_printf("  FAIL  %s\n", label);
        bm_printf("    got:"); for (i=0;i<n;i++) bm_printf(" %4d", (int)got[i]); bm_printf("\n");
        bm_printf("    exp:"); for (i=0;i<n;i++) bm_printf(" %4d", (int)exp[i]); bm_printf("\n");
        g_fail++;
    }
}

int main(void)
{
    bm_printf("\n=== TENSOR LIB TEST START ===\n");
    tr_tensor_init();

    // ── TEST 1: tr_matmul (software path) ────────────────────────────────────
    // A[4][8] = identity tile (A[m][m]=1, rest 0), x[8]={10,-5,0,25,0,0,0,0}
    // acc[4] = {10, -5, 0, 25}, mult=1, shift=0 → y = {10, -5, 0, 25}
    bm_printf("\n[TEST 1] tr_matmul (software, 4x8 identity tile)\n");
    {
        int8_t A[4][8] = {{1,0,0,0,0,0,0,0},
                           {0,1,0,0,0,0,0,0},
                           {0,0,1,0,0,0,0,0},
                           {0,0,0,1,0,0,0,0}};
        int8_t x[8]    = {10, -5, 0, 25, 0, 0, 0, 0};
        int8_t y[4]    = {0};
        int8_t exp[4]  = {10, -5, 0, 25};
        tr_matmul(&A[0][0], x, y, 4, 8, 1, 0);
        check_vec("y = A*x", y, exp, 4);
    }

    // ── TEST 2: tr_matmul with scale ─────────────────────────────────────────
    // Same A, x. acc = {10,-5,0,25}. mult=2, shift=1 → (acc*2)>>1 = acc = {10,-5,0,25}
    bm_printf("\n[TEST 2] tr_matmul with req_mult=2, shift=1 (2x then >>1 = identity)\n");
    {
        int8_t A[4][8] = {{1,0,0,0,0,0,0,0},
                           {0,1,0,0,0,0,0,0},
                           {0,0,1,0,0,0,0,0},
                           {0,0,0,1,0,0,0,0}};
        int8_t x[8]   = {10, -5, 0, 25, 0, 0, 0, 0};
        int8_t y[4]   = {0};
        int8_t exp[4] = {10, -5, 0, 25};
        tr_matmul(&A[0][0], x, y, 4, 8, 2, 1);
        check_vec("y (scaled)", y, exp, 4);
    }

    // ── TEST 3: tr_gelu (hardware VPU, matches trsoc_test Test 1) ────────────
    // x = {16,-16,0,32} (Q4.4: 1.0,-1.0,0,2.0)
    // Expected GELU out: {15,-1,0,32}  (verified in trsoc_test)
    bm_printf("\n[TEST 3] tr_gelu: {16,-16,0,32} -> {15,-1,0,32}\n");
    {
        int8_t x[4]   = {16, -16, 0, 32};
        int8_t out[4] = {0};
        int8_t exp[4] = {15, -1, 0, 32};
        tr_gelu(x, out, 4);
        check_vec("gelu", out, exp, 4);
    }

    // ── TEST 4: tr_softmax (hardware VPU, matches trsoc_test Test 2) ─────────
    // x = {10,20,30,40}  →  expected {1,2,4,7}
    bm_printf("\n[TEST 4] tr_softmax: {10,20,30,40} -> {1,2,4,7}\n");
    {
        int8_t x[4]   = {10, 20, 30, 40};
        int8_t out[4] = {0};
        int8_t exp[4] = {1, 2, 4, 7};
        tr_softmax(x, out, 4);
        check_vec("softmax", out, exp, 4);
    }

    // ── TEST 5: tr_rmsnorm (hardware VPU, matches trsoc_test Test 3) ─────────
    // x = {16,-16,16,-16}  →  expected {23,-23,23,-23}
    bm_printf("\n[TEST 5] tr_rmsnorm: {16,-16,16,-16} -> {23,-23,23,-23}\n");
    {
        int8_t x[4]   = {16, -16, 16, -16};
        int8_t out[4] = {0};
        int8_t exp[4] = {23, -23, 23, -23};
        tr_rmsnorm(x, out, 4);
        check_vec("rmsnorm", out, exp, 4);
    }

    // ── TEST 6: tr_matmul_gelu (fused, matches trsoc_test Test 4) ────────────
    // A = zero, c_vec passed via zero-dot + c = {10,-5,0,25}, GELU → {8,-2,0,25}
    bm_printf("\n[TEST 6] tr_matmul_gelu: zero-A, c_vec={10,-5,0,25} -> {8,-2,0,25}\n");
    {
        int8_t A[4][8] = {0};
        // Use x = zeros so dot=0, acc=0. Then acc = {0}.
        // We want to test fused path: feed identity c_vec via a non-zero A + x.
        // A[m][m]=1, x={10,-5,0,25,0,0,0,0} -> acc={10,-5,0,25} -> gelu -> {8,-2,0,25}
        int8_t Ai[4][8] = {{1,0,0,0,0,0,0,0},
                            {0,1,0,0,0,0,0,0},
                            {0,0,1,0,0,0,0,0},
                            {0,0,0,1,0,0,0,0}};
        int8_t x[8]   = {10, -5, 0, 25, 0, 0, 0, 0};
        int8_t y[4]   = {0};
        int8_t exp[4] = {8, -2, 0, 25};
        (void)A;  // suppress unused warning
        tr_matmul_gelu(&Ai[0][0], x, y, 4, 8, 1, 0);
        check_vec("matmul+gelu", y, exp, 4);
    }

    // ── TEST 7: tr_add (saturating) ──────────────────────────────────────────
    bm_printf("\n[TEST 7] tr_add: {10,-5,0,25} + {5,5,5,5} -> {15,0,5,30}\n");
    {
        int8_t x[4]   = {10, -5, 0, 25};
        int8_t b[4]   = {5, 5, 5, 5};
        int8_t exp[4] = {15, 0, 5, 30};
        tr_add(x, b, 4);
        check_vec("add", x, exp, 4);
    }

    // ── TEST 8: tr_add saturation ─────────────────────────────────────────────
    bm_printf("\n[TEST 8] tr_add saturation: {120,−120} + {20,−20} -> {127,-128}\n");
    {
        int8_t x[2]   = {120, -120};
        int8_t b[2]   = {20, -20};
        int8_t exp[2] = {127, -128};
        tr_add(x, b, 2);
        check_vec("add_sat", x, exp, 2);
    }

    // ── TEST 9: tr_matmul tiled (8 rows × 8 cols) ────────────────────────────
    // Use a 2×identity block: A[8][8] = diag(1)
    // x[8] = {1,2,3,4,5,6,7,8}, expected y[8] = {1,2,3,4,5,6,7,8}
    bm_printf("\n[TEST 9] tr_matmul tiled 8x8 identity, x={1..8} -> {1..8}\n");
    {
        int8_t A[8][8] = {{1,0,0,0,0,0,0,0},
                           {0,1,0,0,0,0,0,0},
                           {0,0,1,0,0,0,0,0},
                           {0,0,0,1,0,0,0,0},
                           {0,0,0,0,1,0,0,0},
                           {0,0,0,0,0,1,0,0},
                           {0,0,0,0,0,0,1,0},
                           {0,0,0,0,0,0,0,1}};
        int8_t x[8]   = {1, 2, 3, 4, 5, 6, 7, 8};
        int8_t y[8]   = {0};
        int8_t exp[8] = {1, 2, 3, 4, 5, 6, 7, 8};
        tr_matmul(&A[0][0], x, y, 8, 8, 1, 0);
        check_vec("matmul_8x8", y, exp, 8);
    }

    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", g_pass, g_fail);
    bm_printf("=== TENSOR LIB TEST FINISH ===\n");

    sim_finish();
    return 0;
}