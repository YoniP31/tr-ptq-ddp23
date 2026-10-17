#ifndef TR_ATTN_INT_H
#define TR_ATTN_INT_H
/*
 * Integer CPU side of the Llama flash-attention (reference: tools/models/attn_int.py, docs/llama/ROADMAP.md item 2).
 * Pure integer, no hardware access, so it is also compiled on the host for testing (tools/scripts/llama32_1b/test_attn_int.py).
 *
 *   tr_attn_codes   scores (int32) -> Q4.4 int8 codes relative to the row maximum
 *   tr_attn_combine tile offsets z -> log-sum-exp lse and per-tile rescale factors (Q0.16)
 *   (the hardware part, per-tile probabilities and the P.V accumulation, is tr_attn_row in tr_tensor.c)
 */
#include <stdint.h>

// EXP16[d] = round(65536 * exp(-d/16)), d = 0..255
static const uint32_t TR_EXP16[256] = {
    65536, 61565, 57835, 54331, 51039, 47947, 45042, 42313,
    39750, 37341, 35079, 32954, 30957, 29081, 27319, 25664,
    24109, 22649, 21276, 19987, 18776, 17639, 16570, 15566,
    14623, 13737, 12905, 12123, 11388, 10698, 10050, 9441,
    8869, 8332, 7827, 7353, 6907, 6489, 6096, 5726,
    5380, 5054, 4747, 4460, 4190, 3936, 3697, 3473,
    3263, 3065, 2879, 2705, 2541, 2387, 2243, 2107,
    1979, 1859, 1746, 1641, 1541, 1448, 1360, 1278,
    1200, 1128, 1059, 995, 935, 878, 825, 775,
    728, 684, 642, 604, 567, 533, 500, 470,
    442, 415, 390, 366, 344, 323, 303, 285,
    268, 252, 236, 222, 209, 196, 184, 173,
    162, 153, 143, 135, 127, 119, 112, 105,
    99, 93, 87, 82, 77, 72, 68, 64,
    60, 56, 53, 50, 47, 44, 41, 39,
    36, 34, 32, 30, 28, 27, 25, 23,
    22, 21, 19, 18, 17, 16, 15, 14,
    13, 13, 12, 11, 10, 10, 9, 9,
    8, 8, 7, 7, 6, 6, 6, 5,
    5, 5, 4, 4, 4, 4, 3, 3,
    3, 3, 3, 2, 2, 2, 2, 2,
    2, 2, 2, 1, 1, 1, 1, 1,
    1, 1, 1, 1, 1, 1, 1, 1,
    1, 1, 1, 1, 1, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0
};

// LNM12[k] = round(4096 * ln(1 + (k + 0.5)/64)), k = 0..63
static const int16_t TR_LNM12[64] = {
    32, 95, 157, 218, 278, 338, 396, 454,
    511, 567, 622, 677, 731, 784, 836, 888,
    940, 990, 1040, 1089, 1138, 1186, 1234, 1281,
    1328, 1374, 1419, 1464, 1509, 1553, 1596, 1639,
    1682, 1724, 1766, 1807, 1848, 1889, 1929, 1969,
    2008, 2047, 2086, 2124, 2162, 2200, 2237, 2274,
    2310, 2347, 2383, 2418, 2454, 2489, 2523, 2558,
    2592, 2626, 2659, 2693, 2726, 2758, 2791, 2823
};

#define TR_LN2_12 2839   // ln 2 in Q12

// ln(s / 2^16) in Q12, s >= 1; 64-entry mantissa table (max error 0.008 nat)
static inline int32_t tr_attn_ln_q12(uint32_t s)
{
    int L = 31 - __builtin_clz(s);
    int m = (L >= 6) ? (int)((s >> (L - 6)) & 63u) : (int)((s << (6 - L)) & 63u);
    return (L - 16) * TR_LN2_12 + TR_LNM12[m];
}

// Q4.4 code of each of the first n scores: clip(((acc - max(acc)) * mult + 2^19) >> 20, -128, 127); mult per head.
static inline void tr_attn_codes(const int32_t *acc, int n, int32_t mult, int8_t *code)
{
    int32_t mx = acc[0];
    for (int j = 1; j < n; j++) if (acc[j] > mx) mx = acc[j];
    for (int j = 0; j < n; j++) {
        int64_t v = (((int64_t)(acc[j] - mx) * mult) + (1 << 19)) >> 20;
        code[j] = (int8_t)(v > 127 ? 127 : (v < -128 ? -128 : v));
    }
}

// lse (Q4.4) over the live tiles and rescale factors resc[t] = EXP16[lse - z[t]] (Q0.16, 0 for dead tiles).
// At least one tile must be live. Returns lse.
static inline int tr_attn_combine(const int8_t *z, const uint8_t *live, int T, uint32_t *resc)
{
    int zmax = -128, d;
    uint32_t S = 0;
    for (int t = 0; t < T; t++) if (live[t] && z[t] > zmax) zmax = z[t];
    for (int t = 0; t < T; t++) if (live[t]) { d = zmax - z[t]; S += TR_EXP16[d > 255 ? 255 : d]; }
    int lse = zmax + ((tr_attn_ln_q12(S) + 128) >> 8);
    for (int t = 0; t < T; t++) {
        d = lse - z[t];
        resc[t] = live[t] ? TR_EXP16[d < 0 ? 0 : (d > 255 ? 255 : d)] : 0;
    }
    return lse;
}

#endif
