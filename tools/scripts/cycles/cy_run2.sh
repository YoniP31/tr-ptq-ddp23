#!/bin/bash
# cy_run2.sh <run_dir> <app> : simulate the compiled image in <run_dir>/slm_files (no make, so nothing is recompiled)
source /project/generic/users/yonatap/ws/ddp23_pulpenix/sim/cy_env.sh
cd /project/generic/users/yonatap/ws/ddp23_pulpenix/sim/$1 || exit 1
ln -sfn $PULP_ENV/src/ips/pulpenix_sw/apps/$2 app_src_dir
irun -unbuffered -sv -v93 -access rw +TB=tb -timescale 1ns/1ps +define+STD_SIM +define+HAMSA_DIX +define+HAMSA_PREFETCH -top fpgnix_tb +define+DDR_INTRFC+PSD_DDR+SIM_PRELOAD_DDR +define+RTL_SIM +define+FAKED_FAST_SIM_ALTPLL +define+SMART_UART_TB_NON_R2D2 +define+HAMSA_DI +define+ALTERA -f $PULP_ENV/src/tb/altera.f +define+CLK_PERIOD=100 +define+BAUD_RATE=2500000 -f $PULP_ENV/src/tb/fpgnix_tb.f > ../$1.sim.out 2>&1
echo "rc=$?" >> ../$1.sim.out
