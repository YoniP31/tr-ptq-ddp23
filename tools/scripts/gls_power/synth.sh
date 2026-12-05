#!/bin/bash
export CDS_LIC_FILE=5280@enicsw01
D=/project/test_project/users/yonatap/ws/TR-PTQ_runs/udot
cd $D/workspace
env TOPLEVEL=dot_m4n8 IO_DELAY_FRAC=0.1 /tools/cadence/DDI/25.12/GENUS251/bin/genus -batch -no_gui -files ../scripts/genus.tcl -log dot_synth > dot_synth.stdout 2>&1
echo "rc=$?" > $D/synth.done
