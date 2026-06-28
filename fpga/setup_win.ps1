
Set-Alias -Scope global -Name ddp23_prog_fpga_hir -Value ..\ddp23_pnx\fpga\utils\prog_fpgnix_fpga_hir.cmd

function global:ddp23_comp_app {rm loads/$args*  ; cmd /c ..\ddp23_pnx\fpga\win_sw_utils\comp_app_pulpv3_opt3.cmd  $args }

function global:ddp23_load_app { cmd /c python ..\ddp23_pnx\fpga\pyshell\load_app_code.py  $($args[0]) }

function global:ddp23_execute  { cmd /c python ..\ddp23_pnx\fpga\pyshell\pulp_pyshell.py $($args[0])}

function global:ddp23_lx_app   {ddp23_load_app $($args[0]) ; ddp23_execute $($args[1])}

function global:ddp23_clx_app {rm loads/$($args[0])* ; ddp23_comp_app $($args[0]) ; ddp23_lx_app $($args[0]) $($args[1])}