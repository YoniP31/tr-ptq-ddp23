#!/bin/bash
export CDS_LIC_FILE=5280@enicsw01
D=/project/test_project/users/yonatap/ws/TR-PTQ_runs/udot
H=/project/test_project/users/yonatap/ws/TR-PTQ_runs/hier
G=/project/test_project/users/yonatap/ws/TR-PTQ_runs/gls
cd $D/workspace
for gap in 0 3; do for k in gate rtl; do
  t=dot_gap${gap}_$k
  env TOPLEVEL=dot_m4n8 ACTIVITY_VCD=$G/run/dot_gap$gap/$k/activity.vcd ACTIVITY_INSTANCE=tb/dut HIER_TAG=$t IO_DELAY_FRAC=0.1 /tools/cadence/DDI/25.12/GENUS251/bin/genus -batch -no_gui -files $H/tcl/hier.tcl -log $t > $H/workspace/$t.stdout 2>&1
  echo "$t rc=$?" >> $D/power.status
done; done
echo done >> $D/power.status
