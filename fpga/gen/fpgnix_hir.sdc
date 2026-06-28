# Written by Synplify Premier version map610dev, Build 033R. Synopsys Run ID: sid1619905226 
# Top Level Design Parameters 

# Clocks 
create_clock -period 40.000 -waveform {0.000 20.000} -name {clk25} [get_ports {altera_clk25mhz}] 
create_clock -period 200.000 -waveform {1.000 101.000} -name {tck} [get_ports {TCK}] 

# Virtual Clocks 

# Generated Clocks 
derive_pll_clocks
if {[get_collection_info -size [get_clocks {altera_pll|altpll_component|*|clk[0]}]] == 1} {
        set default_clkgroup___0  [get_clock_info -name [get_clocks {altera_pll|altpll_component|*|clk[0]}]]
} else {
        set default_clkgroup___0  {0}
        post_message -type warning "Warning:  Could not identify clock: altera_pll|altpll_component|*|clk[0]"
}
create_generated_clock -name {openocd_bitbang_Z81|openocd_jtag_tck_derived_clock} -add -divide_by 1 -master_clock [get_clocks $default_clkgroup___0] -source [get_pins {msystem|peripherals_i|apb_uart_sv_i|openocd_bitbang|openocd_jtag_tck|clk}] [get_pins {msystem|peripherals_i|apb_uart_sv_i|openocd_bitbang|openocd_jtag_tck|q}] 

# Paths Between Clocks 

# Multicycle Constraints 
set_multicycle_path 2 -setup -from [get_clocks {openocd_bitbang_Z81|openocd_jtag_tck_derived_clock}] -to [get_clocks {openocd_bitbang_Z81|openocd_jtag_tck_derived_clock}] 
set_multicycle_path 1 -hold -from [get_clocks {openocd_bitbang_Z81|openocd_jtag_tck_derived_clock}] -to [get_clocks {openocd_bitbang_Z81|openocd_jtag_tck_derived_clock}] 

# Point-to-point Delay Constraints 

# False Path Constraints 

# Output Load Constraints 

# Driving Cell Constraints 

# Input Delay Constraints 
set_input_delay -clock [get_clocks {clk25}] {10} [get_ports {sys_rst}]
set_input_delay -clock [get_clocks {clk25}] {10} [get_ports {uart_rx}]
set_input_delay -clock [get_clocks {tck}] {50} [get_ports {nTRST}]
set_input_delay -clock [get_clocks {tck}] {50} [get_ports {TDI}]
set_input_delay -clock [get_clocks {tck}] {50} [get_ports {TMS}]
set_input_delay -clock [get_clocks {clk25}] {10} [get_ports {nSRST}]

# Output Delay Constraints 
set_output_delay -clock [get_clocks {clk25}] {10} [get_ports {uart_tx}]
set_output_delay -clock [get_clocks {clk25}] {10} [get_ports {led[0]}]
set_output_delay -clock [get_clocks {clk25}] {10} [get_ports {led[1]}]
set_output_delay -clock [get_clocks {clk25}] {10} [get_ports {led[2]}]
set_output_delay -clock [get_clocks {clk25}] {10} [get_ports {led[3]}]
set_output_delay -clock [get_clocks {tck}] {50} [get_ports {TDO}]

# Wire Loads 

# Other Constraints 

# syn_hier Attributes 

# set_case Attributes 

# Clock Delay Constraints 
set clkgrp0 [list clk25]
set clkgrp1 [list tck]
set default_clkgroup [list openocd_bitbang_Z81|openocd_jtag_tck_derived_clock \
                             $default_clkgroup___0]
set_clock_groups -asynchronous -group $clkgrp0 -group $clkgrp1 -group $default_clkgroup

# syn_mode Attributes 

# Cells 

# Port DRC Rules 

# Input Transition Constraints 

# Unused constraints (intentionally commented out) 


# Non-forward-annotatable constraints (intentionally commented out) 

# Block Path constraints 

derive_clock_uncertainty
