#!/bin/bash
# Runs the three tr_nonlinear_vpu RTL verification scripts (Xcelium, tcsh) and saves
# the logs that `gen_final.py summary` turns into the verification tables:
#   out/rtl_sweep_final.log         6 formats x GELU/Softmax/RMSNorm decay+growth, RTL vs golden
#   out/rtl_cast_check_final.log    saturating-cast RTL vs a wrap-cast copy, same inputs
#   out/rtl_outlier_check_final.log RTL vs model on the outlier-grid stimulus behind final_error_outlier.csv
# Usage: tools/scripts/vpu_precision/run_rtl_checks.sh     (several minutes)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$HERE/out"
TB=../tb_soc/tr_nonlinear_vpu
mkdir -p "$OUT"
cd "$HERE/../../../src/ips/tr_ptq/workspace" || exit 1
tcsh $TB/sweep_tr_nonlinear_vpu.sh 2>&1 | grep -E "===|PASS|FAIL" > "$OUT/rtl_sweep_final.log"
tcsh $TB/wmac_cast_check.sh        2>&1 | grep -vE "^\s*$"        > "$OUT/rtl_cast_check_final.log"
tcsh $TB/outlier_rtl_check.sh      2>&1 | grep -vE "^\s*$"        > "$OUT/rtl_outlier_check_final.log"
echo "logs written to $OUT"
fails=$(cat "$OUT"/rtl_*_final.log | grep -c FAIL)
echo "FAIL lines in the logs: $fails"
[ "$fails" -eq 0 ]   # exit status 0 only if every check passed
