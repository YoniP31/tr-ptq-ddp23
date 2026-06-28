@echo off

set app_name=%1

copy   ..\..\..\runspace\loads\%app_name%_data.mif  proj_1_app_data32_altsyncram_component.mif      > NUL
copy   ..\..\..\runspace\loads\%app_name%_instr.mif proj_1_app_instr128_altsyncram_component.mif    > NUL

echo Updating default FPGA bitstream application with %app_name%

echo *** UPDATE_MIF (update_mif.log) ***

quartus_cdb.exe --update_mif fpgnix_hir > update_mif.log

echo *** ASM (update_asm.log) ***
quartus_asm.exe fpgnix_hir > update_asm.log

echo *** JIC (jic.log) ***
quartus_cpf.exe -c output_files\fpgnix_hir.cof > jic.log

echo *** SVF (update_svf.log) ***
quartus_cpf.exe -c -q 25MHz -g 3.3 -n p output_files\fpgnix_hir.sof output_files\fpgnix_hir.svf > update_svf.log

del *.mif

@echo on
