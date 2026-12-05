#!/bin/bash
export CDS_LIC_FILE=5280@enicsw01
H=/project/test_project/users/yonatap/ws/TR-PTQ_runs/hier
G=/project/test_project/users/yonatap/ws/TR-PTQ_runs/gls
cd $H/workspace
rm -f ../status_gls
for n in ${NAMES:-tr_rmsnorm vpu_rmsnorm tr_swiglu vpu_swiglu tr_softmax vpu_softmax}; do
  case $n in vpu_*) m=tr_nonlinear_vpu;; *) m=$n;; esac
  for k in gate rtl; do
    env TOPLEVEL=$m ACTIVITY_VCD=$G/run/$n/$k/activity.vcd ACTIVITY_INSTANCE=tb/dut HIER_TAG=mt_${n}_$k IO_DELAY_FRAC=0.1 /tools/cadence/DDI/25.12/GENUS251/bin/genus -batch -no_gui -files ../tcl/hier.tcl -log mt_${n}_$k > mt_${n}_$k.stdout 2>&1
    echo "$n $k rc=$?" >> ../status_gls
  done
done
echo done >> ../status_gls
