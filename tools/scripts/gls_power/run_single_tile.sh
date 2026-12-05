#!/bin/bash
export CDS_LIC_FILE=5280@enicsw01
H=/project/test_project/users/yonatap/ws/TR-PTQ_runs/hier
V=/project/generic/users/yonatap/ws/ddp23_pulpenix/ddp23_pnx/src/ips/tr_ptq/workspace
cd $H/workspace
run() { # module vcd instance tag
  env TOPLEVEL=$1 ACTIVITY_VCD=$V/$2 ACTIVITY_INSTANCE=$3 HIER_TAG=$4 IO_DELAY_FRAC=0.1 /tools/cadence/DDI/25.12/GENUS251/bin/genus -batch -no_gui -files ../tcl/hier.tcl -log $4 > $4.stdout 2>&1
  echo "$4 rc=$?" >> ../status
}
rm -f ../status
for op in rmsnorm swiglu softmax; do
  run tr_nonlinear_vpu tr_nonlinear_vpu_${op}_power_activity.vcd tr_nonlinear_vpu_${op}_energy_tb/dut vpu_$op
  run tr_$op tr_${op}_power_activity.vcd tr_${op}_energy_tb/dut tr_$op
done
echo done >> ../status
