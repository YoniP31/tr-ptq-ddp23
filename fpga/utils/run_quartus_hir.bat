@echo off

echo *** MAP (map.log) ***
quartus_map.exe fpgnix_hir > map.log

echo *** FIT (fit.log) ***
quartus_fit.exe fpgnix_hir > fit.log

echo *** ASM (asm.log) ***
quartus_asm.exe fpgnix_hir > asm.log

echo *** STA (sta.log) ***
quartus_sta.exe fpgnix_hir > sta.log

echo *** SVF (svf.log) ***
quartus_cpf.exe -c -q 25MHz -g 3.3 -n p output_files\fpgnix.sof output_files\fpgnix.svf > svf.log

echo *** JIC (jic.log) ***
quartus_cpf.exe -c fpgnix_hir.cof > jic.log

REM echo *** SVF_FLASH (svf_flash.log) ***
REM quartus_cpf.exe -c -q 25MHz -g 3.3 -n p output_files\fpgnix.cdf output_files\fpgnix_flash.svf > svf_flash.log

@echo on
