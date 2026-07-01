/*
 * ddr_loopback_test — fast (seconds) isolation of the DDR store/load path.
 *
 * The full vit_inference weight load completes (5.7 MB streamed) but W_Q[0]
 * reads back all-zero.  store_to_ddr / load_from_ddr are symmetric (both do
 * ddr_addr += 16 before the access), so a direct round-trip at matching
 * addresses should pass.  This test writes a known pattern with store_to_ddr
 * and reads it back with load_from_ddr at several DDR addresses (including deep
 * in the weight region), with NO UART file transfer.
 *
 *   All PASS  -> raw DDR path is fine; the bug is in the weight-load path
 *                (pyshell -> buf -> store_to_ddr), not the addressing.
 *   Any FAIL  -> store_to_ddr/load_from_ddr addressing itself is broken.
 */
#include <ddp23_libs.h>
#include <ddr_lib.h>

#define NWORDS 32   /* 128 bytes = 8 quad-words */

static unsigned int wr[NWORDS];
static unsigned int rd[NWORDS];

int main(void)
{
    bm_printf("\n=== DDR LOOPBACK TEST ===\n");
    init_ddr();
    bm_printf("[DDR] calibrated\n");

    for (int i = 0; i < NWORDS; i++) wr[i] = 0xA5000000u | (unsigned)(i + 1);

    /* base 0, a small offset, and addresses inside the 5.69 MB weight region. */
    unsigned int addrs[6] = {0x0u, 0x10u, 0x1000u, 0x100000u, 0x300000u, 0x500000u};

    for (int t = 0; t < 6; t++) {
        unsigned int addr = addrs[t];
        for (int i = 0; i < NWORDS; i++) rd[i] = 0xDEADBEEFu;

        store_to_ddr((volatile unsigned int *)wr, addr, NWORDS, /*do_print=*/0);
        load_from_ddr((volatile unsigned int *)rd, addr, NWORDS, /*do_print=*/0);

        int firstbad = -1;
        for (int i = 0; i < NWORDS; i++)
            if (rd[i] != wr[i]) { firstbad = i; break; }

        if (firstbad < 0)
            bm_printf("addr %08x: PASS  rd[0..3]= %08x %08x %08x %08x\n",
                      addr, rd[0], rd[1], rd[2], rd[3]);
        else
            bm_printf("addr %08x: FAIL @word %d  wr=%08x rd=%08x  rd[0..3]= %08x %08x %08x %08x\n",
                      addr, firstbad, wr[firstbad], rd[firstbad],
                      rd[0], rd[1], rd[2], rd[3]);
    }

    bm_printf("=== DDR LOOPBACK TEST DONE ===\n");
    sim_finish();
    return 0;
}