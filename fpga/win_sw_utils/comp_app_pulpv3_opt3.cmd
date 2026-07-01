@echo off

REM  Compile C source

set app_name=%1

REM Optional extra firmware defines for the app translation unit.
REM   e.g.  (PowerShell)  $env:APP_CDEFINES="-DSIM_QUICK_TEST"   before compiling.
REM Defaults to a harmless space so the gcc line stays valid when it is unset.
if not defined APP_CDEFINES set "APP_CDEFINES= "

echo Compiling Application %app_name%  (APP_CDEFINES=%APP_CDEFINES%)


REM Apps + SW libs are single-sourced from the simulation repo tree (no copy).
SET RISCV_PULP_SW_APPS=..\ddp23_pnx\src\ips\pulpenix_sw\apps
SET RISCV_GCC_BIN=..\toolchain\pulp-gcc-win64-20200913\bin
SET RISCV_PULP_LIBS=%RISCV_PULP_SW_APPS%\libs
SET RISCV_PULP_SW_APPS_REF=%RISCV_PULP_SW_APPS%\ref
SET RISCV_PULP_SW_UTILS=..\ddp23_pnx\fpga\win_sw_utils
SET FPGNIX_SW_INC=..\ddp23_pnx\fpga\fpgnix_sw_inc

REM DELETE OLD COMPILATION OUTPUT FILES
IF EXIST loads/%app_name%_elf_read.txt    DEL /F loads/%app_name%_elf_read.txt
IF EXIST loads/%app_name%_instr_loadh.txt DEL /F loads/%app_name%_instr_loadh.txt
IF EXIST loads/%app_name%_data_loadh.txt  DEL /F loads/%app_name%_data_loadh.txt 
IF EXIST loads/%app_name%_instr.mif       DEL /F loads/%app_name%_instr.mif      
IF EXIST loads/%app_name%_data.mif        DEL /F loads/%app_name%_data.mif       
IF EXIST loads/%app_name%.s19             DEL /F loads/%app_name%.s19            


%RISCV_GCC_BIN%\riscv32-unknown-elf-gcc  -O3 -march=rv32imxpulpv3 -mabi=ilp32  ^
-Wextra -Wall ^
-Wno-unused-parameter -Wno-unused-variable -Wno-unused-function ^
-fdata-sections -ffunction-sections -fdiagnostics-color=always  ^
-I%RISCV_PULP_LIBS%\sys_lib\inc ^
-L%RISCV_PULP_SW_APPS_REF% ^
-I%RISCV_PULP_LIBS%\misc_lib\inc ^
-I%RISCV_PULP_SW_APPS%\libs\iosim_lib\inc ^
-I%RISCV_PULP_SW_APPS%\libs\string_lib\inc ^
-I%RISCV_PULP_SW_APPS%\libs\bm_printf_lib ^
-I%RISCV_PULP_SW_APPS%\libs\ddr_lib ^
-I%RISCV_PULP_SW_APPS%\libs\tr_tensor_lib ^
-I%FPGNIX_SW_INC% ^
-T%RISCV_PULP_SW_APPS_REF%\link.riscv.ld -nostartfiles -Wl,--gc-sections ^
-D__riscv__ ^
-DFPGNIX ^
-DFPGA_EMUL ^
-DDI_ON ^
-DHAS_FLOAT ^
-DBAUD_RATE=115200 ^
-DCLK_PERIOD=100 ^
%APP_CDEFINES% ^
%RISCV_PULP_SW_APPS%\%app_name%\*.c ^
%RISCV_PULP_SW_APPS_REF%\crt0.riscv.tmp_no_eret.S ^
%RISCV_PULP_SW_APPS%\libs\sys_lib\src\exceptions.c ^
%RISCV_PULP_SW_APPS%\libs\sys_lib\src\gpio.c ^
%RISCV_PULP_SW_APPS%\libs\sys_lib\src\i2c.c ^
%RISCV_PULP_SW_APPS%\libs\sys_lib\src\int.c ^
%RISCV_PULP_SW_APPS%\libs\sys_lib\src\timer.c ^
%RISCV_PULP_SW_APPS%\libs\sys_lib\src\rcg.c ^
%RISCV_PULP_SW_APPS%\libs\sys_lib\src\uart.c ^
%RISCV_PULP_SW_APPS%\libs\sys_lib\src\utils.c ^
%RISCV_PULP_SW_APPS%\libs\iosim_lib\src\iosim.c ^
%RISCV_PULP_SW_APPS%\libs\bm_printf_lib\bm_printf.c ^
%RISCV_PULP_SW_APPS%\libs\ddr_lib\ddr_lib.c ^
%RISCV_PULP_SW_APPS%\libs\tr_tensor_lib\tr_tensor.c ^
-o %app_name%.elf

%RISCV_GCC_BIN%\riscv32-unknown-elf-objdump  -d %app_name%.elf > loads/%app_name%_elf_read.txt
 
%RISCV_GCC_BIN%\riscv32-unknown-elf-objcopy  --srec-len 1 --output-target=srec %app_name%.elf %app_name%.s19

python %RISCV_PULP_SW_UTILS%\s19to_loadh.py .\%app_name%.s19 0x00000000 0x00100000
python %RISCV_PULP_SW_UTILS%\s19to_mif.py   .\%app_name%.s19 0x00000000 0x00100000 

move instr_loadh.txt      loads/%app_name%_instr_loadh.txt > NUL
move tcdm_bank0_loadh.txt loads/%app_name%_data_loadh.txt  > NUL

move app_instr128.mif     loads/%app_name%_instr.mif       > NUL
move app_data32.mif       loads/%app_name%_data.mif        > NUL


move %app_name%.s19 loads/%app_name%.s19 > NUL
del %app_name%.elf

