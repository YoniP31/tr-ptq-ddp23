// Real Llama-3.2-1B on the host: the firmware sources (tr_llama.c, tr_tensor.c) against the software XLR2 model, weights streamed from the
// DDR image written by tools/scripts/llama32_1b/export_fw_model.py. Prompts are given as token ids (tokenization stays in Python).
//
//   llama_host <model.bin> <logits_out.bin|-> <token> <token> ...      (the first token must be BOS)
//   llama_host --ppl <model.bin> <nll_out.bin> <token> <token> ...     (negative log-likelihood of every token from the third on)
//
// Prints the argmax of the last position and the top-5 logits; writes all vocab logits as float32 when a file is given.
// With --ppl it writes, as float64, -log p(ids[p+1] | ids[0..p]) for p = 1 .. n-2 (position 0 is the BOS whose hidden state is not computed:
// its K/V come precomputed, so the token after BOS is not scored).
// Memory the target would need besides the DDR image: the KV cache and the small work buffers below.
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <time.h>
#include <math.h>
#include "tr_tensor.h"
#include "tr_llama.h"
#include "ddr_lib.h"
#include "model_layout.h"

#define H   TRM_HEADS
#define HKV TRM_KV_HEADS
#define D   TRM_HEAD_DIM
#define HID TRM_HIDDEN
#define FFN TRM_FFN

static float   xn[HID], q[H * D], k[HKV * D], v[HKV * D], attn[H * D], tmp[HID], gate[FFN], up[FFN], sbuf[TR_LLAMA_SBUF], rope[2 * D];
static int8_t  x8[FFN], g8[FFN], u8[FFN], q8[H * D];
static int16_t y16[FFN];
static int32_t acc[FFN];
static float   qs[H], ks[HKV], vs[HKV];
static int32_t smult[H];
static float   x[HID];
static uint16_t ebuf[HID];

int main(int argc, char **argv)
{
    int ppl = 0;
    if (argc > 1 && !strcmp(argv[1], "--ppl")) { ppl = 1; argv++; argc--; }
    if (argc < 4) { fprintf(stderr, "usage: %s [--ppl] model.bin out.bin|- token...\n", argv[0]); return 1; }
    if (tr_host_ddr_open_bin(argv[1])) { fprintf(stderr, "cannot open %s\n", argv[1]); return 1; }
    const int n = argc - 3;
    int *ids = malloc(sizeof(int) * n);
    for (int i = 0; i < n; i++) ids[i] = atoi(argv[3 + i]);
    if (n > TRM_MAXPOS) { fprintf(stderr, "prompt longer than the RoPE table (%d)\n", TRM_MAXPOS); return 1; }

    TrLlamaCfg cfg = { HID, H, HKV, D, FFN };
    TrLlamaHead hd = { TRM_VOCAB, TRM_G_EMBED, { 0, TRM_G_FINAL_NORM }, TRM_G_LM_W, { 0, TRM_G_LM_S } };
    TrLlamaScratch s = { xn, q, k, v, attn, tmp, sbuf, rope, gate, up, x8, g8, u8, y16, q8, acc };
    int8_t *kc[TRM_LAYERS], *vc[TRM_LAYERS];
    for (int L = 0; L < TRM_LAYERS; L++) {
        kc[L] = calloc((size_t)n * HKV * D, 1); vc[L] = calloc((size_t)n * HKV * D, 1);
        load_from_ddr((volatile unsigned int *)kc[L], TRM_LAYER_OFFSET[L] + TRM_F_BOS_K, HKV * D / 4, 0);     // BOS at position 0
        load_from_ddr((volatile unsigned int *)vc[L], TRM_LAYER_OFFSET[L] + TRM_F_BOS_V, HKV * D / 4, 0);
    }

    clock_t t0 = clock();
    float *logits = malloc(sizeof(float) * TRM_VOCAB);
    double *nll = ppl ? malloc(sizeof(double) * n) : NULL;
    for (int p = 1; p < n; p++) {
        tr_llama_embed(&hd, HID, ids[p], x, ebuf);
        for (int L = 0; L < TRM_LAYERS; L++) {
            const uint32_t b = TRM_LAYER_OFFSET[L];
            load_from_ddr((volatile unsigned int *)qs, b + TRM_F_QSCALE, H, 0);
            load_from_ddr((volatile unsigned int *)ks, b + TRM_F_KSCALE, HKV, 0);
            load_from_ddr((volatile unsigned int *)vs, b + TRM_F_VSCALE, HKV, 0);
            load_from_ddr((volatile unsigned int *)smult, b + TRM_F_SMULT, H, 0);
            TrLlamaLayer w = {
                { 0, b + TRM_F_LN1 }, { 0, b + TRM_F_LN2 },
                { 0, b + TRM_F_WQ, { 0, b + TRM_F_SQ } }, { 0, b + TRM_F_WK, { 0, b + TRM_F_SK } }, { 0, b + TRM_F_WV, { 0, b + TRM_F_SV } },
                { 0, b + TRM_F_WO, { 0, b + TRM_F_SO } }, { 0, b + TRM_F_WG, { 0, b + TRM_F_SG } }, { 0, b + TRM_F_WU, { 0, b + TRM_F_SU } },
                { 0, b + TRM_F_WD, { 0, b + TRM_F_SD } },
                { 0, TRM_G_COS }, { 0, TRM_G_SIN }, qs, ks, vs, smult };
            TrKv kv = { kc[L], vc[L] };
            int rc = tr_llama_layer(&cfg, &w, &kv, &s, x, p);
            if (rc) { fprintf(stderr, "layer %d position %d returned %d\n", L, p, rc); return 2; }
        }
        if (ppl && p + 1 < n) {
            tr_llama_head(&cfg, &hd, &s, x, logits);
            double m = logits[0];
            for (int i = 1; i < TRM_VOCAB; i++) if (logits[i] > m) m = logits[i];
            double sum = 0.0;
            for (int i = 0; i < TRM_VOCAB; i++) sum += exp((double)logits[i] - m);
            nll[p - 1] = m + log(sum) - (double)logits[ids[p + 1]];
        }
        fprintf(stderr, "position %d/%d done (%.1f s)\n", p, n - 1, (double)(clock() - t0) / CLOCKS_PER_SEC);
    }
    if (ppl) {
        FILE *f = fopen(argv[2], "wb"); fwrite(nll, 8, n - 2, f); fclose(f);
        double tot = 0; for (int i = 0; i < n - 2; i++) tot += nll[i];
        printf("scored %d tokens, mean nll %.4f, ppl %.3f\n", n - 2, tot / (n - 2), exp(tot / (n - 2)));
        return 0;
    }
    int tok = tr_llama_head(&cfg, &hd, &s, x, logits);
    int top[5] = {0}; 
    for (int j = 0; j < 5; j++) {
        int bi = -1;
        for (int i = 0; i < TRM_VOCAB; i++) {
            int used = 0; for (int m = 0; m < j; m++) if (top[m] == i) used = 1;
            if (!used && (bi < 0 || logits[i] > logits[bi])) bi = i;
        }
        top[j] = bi;
    }
    printf("next token %d\n", tok);
    for (int j = 0; j < 5; j++) printf("  top%d: token %d logit %.4f\n", j + 1, top[j], logits[top[j]]);
    if (strcmp(argv[2], "-")) { FILE *f = fopen(argv[2], "wb"); fwrite(logits, 4, TRM_VOCAB, f); fclose(f); }
    return 0;
}
