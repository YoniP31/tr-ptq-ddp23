#!/bin/bash
export CDS_INST_DIR=/tools/cadence/XCELIUM/25.09.002 CDS_LIC_FILE=5280@enicsw01
X="/tools/cadence/XCELIUM/25.09.002/tools/bin/xrun -64bit"
G=/project/test_project/users/yonatap/ws/TR-PTQ_runs/gls
D=/project/test_project/users/yonatap/ws/TR-PTQ_runs/udot
CELLS=$(grep -v '^//\|^--\|^$' /project/test_project/users/yonatap/ws/TR-PTQ/libraries/libraries.ARM65LP_SC.f | grep '\.v$')
for gap in 0 3; do
  for kind in rtl gate; do
    d=$G/run/dot_gap$gap/$kind; rm -rf $d; mkdir -p $d; cd $d
    if [ $kind = rtl ]; then SRC="$D/tr-vpu_rtl/rtl_soc/mult_engines/mac_array_engine.sv $D/tr-vpu_rtl/rtl_soc/dot_product_engine/dot_product_engine.sv $D/tr-vpu_rtl/rtl_soc/dot_m4n8.sv"; OPT=""; else SRC="$D/export/dot_m4n8/post_synth/dot_m4n8.v $CELLS"; OPT="+define+GATE -notimingchecks -maxdelays"; fi
    $X -sv -timescale 1ns/1ps -access +rwc -top tb $OPT +define+GAP=$gap +define+OUTDIR="\"$d\"" +define+DATADIR="\"$G\"" $SRC $G/tb_dot.sv > xrun.out 2>&1
    echo "dot gap$gap $kind rc=$? $(grep -E '^CYCLES|WATCHDOG' xrun.out) ref=$(cmp -s out.txt $G/dot_ref.txt && echo match || echo DIFFER) $(grep -o 'Annotated = [0-9.]*% ([0-9.]*/' xrun.out | head -1)"
  done
done
