#ifndef HOST_DDP23_LIBS_H
#define HOST_DDP23_LIBS_H
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include "bm_printf.h"
#include "ddr_lib.h"
#define sim_finish() exit(0)
#define ENABLE_CYCLE_COUNT                       // no cycle counter on the host: the CY lines print 0
static inline int get_cycle_count(void) { return 0; }
#endif
