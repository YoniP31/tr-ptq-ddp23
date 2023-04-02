setenv PULP_ENV /project/generic/users/$USER/ws/ddp23_pulpenix/ddp23_pnx
setenv MY_DDP23_APPS $PULP_ENV/src/ips/pulpenix_sw/apps
setenv PULP_GCC_BIN /opt/pulp/pulp-gcc-centos6-20200913/bin
alias ddp23_make "qrun make -f $PULP_ENV/src/tb/sim.make BAUD_RATE=2500000"
