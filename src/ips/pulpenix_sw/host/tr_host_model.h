#ifndef TR_HOST_MODEL_H
#define TR_HOST_MODEL_H
/*
 * Software model of the XBOX XLR2 slot (xbox_xlr_trsoc + tr_soc_top_int) for compiling the firmware on the host (-DTR_HOST_MODEL).
 * The firmware writes the same registers and SRAM lines as on the platform; XLR2_FIRE() executes the selected command at once with the
 * bit-exact golden models of src/ips/tr_ptq/emulation/tr_math_model.hpp and sets the done flag. See host/tr_host_model.cpp.
 */
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif
extern uint8_t  tr_host_mem[2][256][32];        // MEM0 / MEM1: 256 lines of 32 bytes
extern uint32_t tr_host_regs[32];               // host_regs
void tr_host_fire(void);
#ifdef __cplusplus
}
#endif

#define _TCM(mem, line, word) ((uintptr_t)&tr_host_mem[(mem)][(line)][(word) * 4])
#define XLR2_REG(n) ((volatile uint32_t *)&tr_host_regs[(n)])
#define XLR2_FIRE() tr_host_fire()

#endif
