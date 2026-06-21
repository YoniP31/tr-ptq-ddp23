#include <ddp23_libs.h>
#include <tr_tensor.h>

#define XBOX_TCM_BASE 0x00200000u
#define TCM(mem, line, word) \
    (XBOX_TCM_BASE + (unsigned)(mem)*1024*32 + (unsigned)(line)*32 + (unsigned)(word)*4)

#define SRAM_BYTE(mem, line, byte) \
    ((volatile int8_t *)(TCM((mem),(line),0) + (byte)))
#define SRAM_WORD(mem, line, word) \
    ((volatile uint32_t *) TCM((mem),(line),(word)))

static int g_pass = 0, g_fail = 0;

static void check(const char *label, int got, int exp)
{
    if (got == exp) { bm_printf("  PASS  %s\n", label); g_pass++; }
    else { bm_printf("  FAIL  %s  got=%d  exp=%d\n", label, got, exp); g_fail++; }
}

int main(void)
{
    bm_printf("\n=== DMA TEST START ===\n");
    tr_tensor_init();

    // TEST 1: MEM0→MEM1 copy, 1 line
    // Source bytes: b & 0x7F for b=0..31  (0x00,0x01,...,0x1F)
    bm_printf("\n[TEST 1] tr_dma_copy MEM0:line2 -> MEM1:line2 (1 line)\n");
    {
        *SRAM_WORD(0, 2, 0) = 0x03020100u; *SRAM_WORD(0, 2, 1) = 0x07060504u;
        *SRAM_WORD(0, 2, 2) = 0x0b0a0908u; *SRAM_WORD(0, 2, 3) = 0x0f0e0d0cu;
        *SRAM_WORD(0, 2, 4) = 0x13121110u; *SRAM_WORD(0, 2, 5) = 0x17161514u;
        *SRAM_WORD(0, 2, 6) = 0x1b1a1918u; *SRAM_WORD(0, 2, 7) = 0x1f1e1d1cu;
        for (int w = 0; w < 8; w++) *SRAM_WORD(1, 2, w) = 0;
        bm_printf("  SRC MEM0:2 before copy: w0=%08x w1=%08x\n",
                  (unsigned)*SRAM_WORD(0,2,0), (unsigned)*SRAM_WORD(0,2,1));
        tr_dma_copy(0, 2, 1, 2, 1);
        bm_printf("  DST MEM1:2 after copy:\n");
        for (int w = 0; w < 8; w++)
            bm_printf("    w[%d]=0x%08x\n", w, (unsigned)*SRAM_WORD(1,2,w));
        int ok = 1, fail_b = -1;
        for (int b = 0; b < 32; b++)
            if (*SRAM_BYTE(1, 2, b) != (int8_t)(b & 0x7F)) { ok = 0; fail_b = b; break; }
        if (!ok) bm_printf("  first mismatch at byte %d: got=%d exp=%d\n",
                           fail_b, (int)*SRAM_BYTE(1,2,fail_b), (int)(int8_t)(fail_b & 0x7F));
        check("copy MEM0->MEM1 byte[0..31]", ok, 1);
    }

    // TEST 2: MEM0→MEM0 copy, 1 line (same bank)
    // Source MEM0:2 already set from TEST 1. Dest MEM0:3 pre-filled with 0xFF.
    bm_printf("\n[TEST 2] tr_dma_copy MEM0:line2 -> MEM0:line3 (same bank)\n");
    {
        for (int w = 0; w < 8; w++) *SRAM_WORD(0, 3, w) = 0xFFFFFFFFu;
        tr_dma_copy(0, 2, 0, 3, 1);
        bm_printf("  DST MEM0:3 after copy:\n");
        for (int w = 0; w < 8; w++)
            bm_printf("    w[%d]=0x%08x\n", w, (unsigned)*SRAM_WORD(0,3,w));
        int ok = 1, fail_b = -1;
        for (int b = 0; b < 32; b++)
            if (*SRAM_BYTE(0, 3, b) != (int8_t)(b & 0x7F)) { ok = 0; fail_b = b; break; }
        if (!ok) bm_printf("  first mismatch at byte %d: got=%d exp=%d\n",
                           fail_b, (int)*SRAM_BYTE(0,3,fail_b), (int)(int8_t)(fail_b & 0x7F));
        check("copy MEM0:2->MEM0:3", ok, 1);
    }

    // TEST 3: Multi-line copy (2 lines)
    // Line 0 (MEM0:2): 0x0A+b for b=0..31
    // Line 1 (MEM0:3): (int8_t)(0x80-b) for b=0..31
    bm_printf("\n[TEST 3] tr_dma_copy MEM0:lines 2-3 -> MEM1:lines 8-9 (2 lines)\n");
    {
        *SRAM_WORD(0, 2, 0) = 0x0d0c0b0au; *SRAM_WORD(0, 2, 1) = 0x11100f0eu;
        *SRAM_WORD(0, 2, 2) = 0x15141312u; *SRAM_WORD(0, 2, 3) = 0x19181716u;
        *SRAM_WORD(0, 2, 4) = 0x1d1c1b1au; *SRAM_WORD(0, 2, 5) = 0x21201f1eu;
        *SRAM_WORD(0, 2, 6) = 0x25242322u; *SRAM_WORD(0, 2, 7) = 0x29282726u;
        *SRAM_WORD(0, 3, 0) = 0x7d7e7f80u; *SRAM_WORD(0, 3, 1) = 0x797a7b7cu;
        *SRAM_WORD(0, 3, 2) = 0x75767778u; *SRAM_WORD(0, 3, 3) = 0x71727374u;
        *SRAM_WORD(0, 3, 4) = 0x6d6e6f70u; *SRAM_WORD(0, 3, 5) = 0x696a6b6cu;
        *SRAM_WORD(0, 3, 6) = 0x65666768u; *SRAM_WORD(0, 3, 7) = 0x61626364u;
        for (int w = 0; w < 8; w++) *SRAM_WORD(1, 8, w) = 0;
        for (int w = 0; w < 8; w++) *SRAM_WORD(1, 9, w) = 0;
        bm_printf("  SRC MEM0:3 before copy: w0=%08x w1=%08x\n",
                  (unsigned)*SRAM_WORD(0,3,0), (unsigned)*SRAM_WORD(0,3,1));
        tr_dma_copy(0, 2, 1, 8, 2);
        bm_printf("  DST MEM1:8 after copy: w0=%08x w1=%08x\n",
                  (unsigned)*SRAM_WORD(1,8,0), (unsigned)*SRAM_WORD(1,8,1));
        bm_printf("  DST MEM1:9 after copy:\n");
        for (int w = 0; w < 8; w++)
            bm_printf("    w[%d]=0x%08x\n", w, (unsigned)*SRAM_WORD(1,9,w));
        int ok1 = 1, ok2 = 1;
        for (int b = 0; b < 32; b++)
            if (*SRAM_BYTE(1, 8, b) != (int8_t)(0x0A + b)) { ok1 = 0; break; }
        for (int b = 0; b < 32; b++)
            if (*SRAM_BYTE(1, 9, b) != (int8_t)(0x80 - b)) { ok2 = 0; break; }
        if (!ok2) {
            for (int b = 0; b < 32; b++) {
                int8_t got_v = *SRAM_BYTE(1, 9, b);
                int8_t exp_v = (int8_t)(0x80 - b);
                if (got_v != exp_v) {
                    bm_printf("  line1 mismatch byte %d: got=0x%02x exp=0x%02x\n",
                              b, (unsigned)(uint8_t)got_v, (unsigned)(uint8_t)exp_v);
                    break;
                }
            }
        }
        check("multi-line copy: line 0", ok1, 1);
        check("multi-line copy: line 1", ok2, 1);
    }

    // ── TEST 4: XLR3 cycle count (RTL_SIM) ───────────────────────────────────
    bm_printf("\n[TEST 4] XLR3 cycle count (1-line copy should be ~7 cycles)\n");
    {
        *SRAM_BYTE(0, 2, 0) = 42;
        tr_dma_copy(0, 2, 1, 10, 1);
        int cycles = (int)*SRAM_WORD(1, 0, 6);
        bm_printf("  XLR3 hw cycles for 1 line: %d\n", cycles);
        check("cycle_count > 0", cycles > 0, 1);
    }

    // ── TEST 5: double-buffer pattern ─────────────────────────────────────────
    bm_printf("\n[TEST 5] double-buffer pattern: compute tile A, stage tile B, swap\n");
    {
        *SRAM_WORD(0, 14, 2) = (uint32_t)10;
        *SRAM_WORD(0, 14, 3) = (uint32_t)(-5);
        *SRAM_WORD(0, 14, 4) = (uint32_t)0;
        *SRAM_WORD(0, 14, 5) = (uint32_t)25;

        tr_dma_copy(0, 14, 0, 5, 1);

        for (int w = 0; w < 8; w++) *SRAM_WORD(0, 4, w) = 0;
        *SRAM_WORD(0, 5, 0) = 0; *SRAM_WORD(0, 5, 1) = 0;
        *SRAM_WORD(0, 6, 0) = 0; *SRAM_WORD(0, 6, 1) = 0;

        int32_t c0 = (int32_t)*SRAM_WORD(0, 5, 2);
        int32_t c1 = (int32_t)*SRAM_WORD(0, 5, 3);
        int32_t c2 = (int32_t)*SRAM_WORD(0, 5, 4);
        int32_t c3 = (int32_t)*SRAM_WORD(0, 5, 5);
        check("staged c_vec[0] = 10", (int)c0,  10);
        check("staged c_vec[1] = -5", (int)c1,  -5);
        check("staged c_vec[2] = 0",  (int)c2,   0);
        check("staged c_vec[3] = 25", (int)c3,  25);
    }

    bm_printf("\n=== RESULTS: %d passed, %d failed ===\n", g_pass, g_fail);
    bm_printf("=== DMA TEST FINISH ===\n");

    sim_finish();
    return 0;
}
