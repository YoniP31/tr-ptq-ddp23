#!/bin/bash
# sim.sh : RTL and netlist (SDF) simulation of the six multi-tile pilots
export CDS_INST_DIR=/tools/cadence/XCELIUM/25.09.002 CDS_LIC_FILE=5280@enicsw01
X="/tools/cadence/XCELIUM/25.09.002/tools/bin/xrun -64bit"
G=/project/test_project/users/yonatap/ws/TR-PTQ_runs/gls
R=/project/test_project/users/yonatap/ws/TR-PTQ/tr-vpu_rtl
E=/project/test_project/users/yonatap/ws/TR-PTQ_runs/gated_io10/export
CELLS=$(grep -v '^//\|^--\|^$' /project/test_project/users/yonatap/ws/TR-PTQ/libraries/libraries.ARM65LP_SC.f | grep '\.v$')
declare -A MOD=( [tr_rmsnorm]=tr_rmsnorm [tr_swiglu]=tr_swiglu [tr_softmax]=tr_softmax [ibert_rmsnorm]=ibert_rmsnorm [ibert_swiglu]=ibert_swiglu [ibert_softmax]=ibert_softmax [vpu_rmsnorm]=tr_nonlinear_vpu [vpu_swiglu]=tr_nonlinear_vpu [vpu_softmax]=tr_nonlinear_vpu )
for n in ${@:-tr_rmsnorm tr_swiglu tr_softmax vpu_rmsnorm vpu_swiglu vpu_softmax}; do
  m=${MOD[$n]}
  if [ $m = tr_nonlinear_vpu ]; then f=$R/tb_soc/tr_nonlinear_vpu/tr_nonlinear_vpu_rmsnorm_energy.f; else case $m in ibert_*) f=$R/tb_baseline/ibert_baseline/$m/${m}_energy.f;; *) f=$R/tb_baseline/tr_baseline/$m/${m}_energy.f;; esac; fi
  RTL=$(grep '\.sv$' $f | grep -v '_tb\.sv' | sed "s|^\.\./|$R/|")
  for kind in rtl gate; do
    d=$G/run/$n/$kind; rm -rf $d; mkdir -p $d; cd $d
    if [ $kind = rtl ]; then SRC="$RTL"; OPT=""; else SRC="$E/$m/post_synth/$m.v $CELLS"; OPT="+define+GATE -notimingchecks -maxdelays"; fi
    $X -sv -timescale 1ns/1ps -access +rwc -top tb $OPT +define+OUTDIR="\"$d\"" +define+DATADIR="\"$G\"" $SRC $G/tb_$n.sv > xrun.out 2>&1
    echo "$n $kind rc=$? $(grep -c '^\*E\|\*F' xrun.out) $(grep -E '^CYCLES|WATCHDOG' xrun.out)"
  done
  r=$G/run/$n/rtl/out.txt; g=$G/run/$n/gate/out.txt
  echo "$n rtl-vs-gate: $(cmp -s $r $g && echo identical || echo DIFFER) lines=$(wc -l < $r) x_in_gate=$(grep -c '[xz] *[0-9]* *x\| x\b' $g)"
done
