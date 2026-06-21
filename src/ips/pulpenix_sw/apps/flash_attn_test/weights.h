// AUTO-GENERATED — DO NOT EDIT
#ifndef FLASH_ATTN_WEIGHTS_H
#define FLASH_ATTN_WEIGHTS_H
#include <stdint.h>

// -- Dimensions and scale factors

#define FA_SEQ_LEN             8
#define FA_HEAD_DIM            8
#define FA_SCORE_MULT          1
#define FA_SCORE_SHIFT         3
#define FA_ATTN_MULT           1
#define FA_ATTN_SHIFT          7

// -- Test inputs and expected output

static const int8_t fa_Q[8][8] = {-7, 5, 3, -1, -1, 6, -7, 3, -5, -7, 0, 8, 4, 4, 4, 5, 0, -6, 6, -1, 0, -2, -5, 7, 5, 2, -2, 5, 1, -1, -1, -5, -7, 1, 7, -7, 6, 6, -4, 2, -6, 4, 3, -2, -7, 8, -1, 7, 3, 5, 4, -5, -2, -1, 0, -8, 1, -6, 4, 3, 7, 4, -2, 8};
static const int8_t fa_K[8][8] = {-2, -3, 7, -2, -7, -1, 5, -5, -1, -6, 3, 0, -3, -5, 1, 3, 7, -1, -6, 6, 2, 3, -7, -3, 5, 6, -1, 5, 6, -2, 7, -4, -4, 3, 2, -6, 6, -5, 5, -8, 5, 5, 5, 3, 0, 3, -4, 5, 1, -1, 0, 1, -8, -6, -4, -7, -1, 3, 3, 0, 6, 1, -7, 5};
static const int8_t fa_V_T[8][8] = {1, 2, 1, 1, -7, 1, 5, -3, 2, -8, -3, -1, 8, -5, -4, -2, 8, 6, -8, -5, 5, -8, 6, -4, 7, -4, -1, 3, -6, 1, 0, 5, 8, 3, -2, -2, -1, 5, -3, -6, -3, -8, -7, -7, 5, 4, 3, -1, 4, -6, 7, 0, 7, -6, 0, 3, 0, -1, -6, -2, -4, -3, 3, 2};
// Tolerance +-1: flash and standard differ by at most 1-2 LSB.
static const int8_t fa_expected[8][8] = {-3, -3, -5, 4, -6, -1, 2, 1, 1, -8, 5, -4, 2, -8, -6, -1, 1, -8, 4, -3, 1, -8, -5, -1, 0, -3, -8, -1, -2, -7, 6, -6, -3, -2, -4, 4, -6, -1, 2, 1, 0, -5, -8, 1, 4, 3, -6, -3, -7, 7, 5, -6, -1, 4, 6, -4, -3, -3, -5, 4, -6, -1, 2, 1};

#endif // FLASH_ATTN_WEIGHTS_H
