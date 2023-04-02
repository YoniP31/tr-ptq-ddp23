export PULP_ENV=/project/tsmc65/users/$USER/ws/DDP2022/ddp23_pulpenix/ddp23_pnx
export MY_DDP23_APPS=$PULP_ENV/src/ips/pulpenix_sw/apps
export PULP_GCC_BIN=/u/engsegel/krayehu/pulp_toolchain/pulp-gcc-centos6-20200913/bin
alias ddp23_make="make -f $PULP_ENV/src/tb/sim.make BAUD_RATE=2500000"

