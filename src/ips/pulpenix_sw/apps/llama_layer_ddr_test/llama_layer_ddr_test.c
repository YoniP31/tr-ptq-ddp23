#include <ddp23_libs.h>
#include <tr_tensor.h>
#include <tr_llama.h>
#include <ddr_lib.h>
#include "weights.h"

#define QD (LL_H * LL_D)
#define KD (LL_HKV * LL_D)
#define MAXV 64                     // >= max(hidden, H*D, ffn)

static int8_t  kcache[LL_T * KD], vcache[LL_T * KD];
static float   sbuf[TR_LLAMA_SBUF], rope[2 * LL_D];
static float   xn[LL_HIDDEN], q[QD], k[KD], v[KD], attn[QD], tmp[LL_HIDDEN], gate[LL_FFN], up[LL_FFN];
static int8_t  x8[MAXV], g8[LL_FFN], u8[LL_FFN], q8[QD];
static int16_t y16[LL_FFN];
static int32_t acc[MAXV];
static float   x[LL_HIDDEN];

static uint32_t bits(float f) { union { float f; uint32_t u; } c; c.f = f; return c.u; }

int main(void)
{
    TrLlamaCfg cfg = { LL_HIDDEN, LL_H, LL_HKV, LL_D, LL_FFN };
    TrLlamaLayer w = {
        { 0, LL_DDR_LN1 }, { 0, LL_DDR_LN2 },
        { 0, LL_DDR_WQ, { 0, LL_DDR_SQ } }, { 0, LL_DDR_WK, { 0, LL_DDR_SK } }, { 0, LL_DDR_WV, { 0, LL_DDR_SV } }, { 0, LL_DDR_WO, { 0, LL_DDR_SO } },
        { 0, LL_DDR_WG, { 0, LL_DDR_SG } }, { 0, LL_DDR_WU, { 0, LL_DDR_SU } }, { 0, LL_DDR_WD, { 0, LL_DDR_SD } },
        { 0, LL_DDR_COS }, { 0, LL_DDR_SIN }, ll_qscale, ll_kscale, ll_vscale, ll_smult };
    TrKv kv = { kcache, vcache };
    TrLlamaScratch s = { xn, q, k, v, attn, tmp, sbuf, rope, gate, up, x8, g8, u8, y16, q8, acc };
    int t, i, bad = 0, first_t = -1, first_i = -1, rc = 0;

    bm_printf("\n=== LLAMA LAYER TEST (DDR WEIGHTS) ===\n");
    tr_tensor_init();
    init_ddr();

    for (t = 0; t < LL_T; t++) {
        for (i = 0; i < LL_HIDDEN; i++) x[i] = ll_x[t][i];
        rc = tr_llama_layer(&cfg, &w, &kv, &s, x, t);
        if (rc) { bm_printf("  layer returned %d at token %d\n", rc, t); break; }
        for (i = 0; i < LL_HIDDEN; i++) {
            if (bits(x[i]) != bits(ll_out_exp[t][i])) {
                if (first_t < 0) { first_t = t; first_i = i; }
                bad++;
            }
        }
    }
    if (rc == 0 && bad == 0) {
        bm_printf("  PASS  %d tokens x %d elements bit-exact\n", LL_T, LL_HIDDEN);
    } else {
        bm_printf("  FAIL  %d mismatching elements, first at token %d element %d: got=%08x exp=%08x\n",
                  bad, first_t, first_i, (unsigned)(first_t < 0 ? 0 : 1), (unsigned)(first_t < 0 ? 0 : 1));
    }
    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", (rc == 0 && bad == 0), !(rc == 0 && bad == 0));
    bm_printf("=== LLAMA LAYER TEST (DDR WEIGHTS) FINISH ===\n");
    sim_finish();
    return 0;
}
