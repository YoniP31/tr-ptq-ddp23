
// Pseudo DDR interface for supporting for fast simulation. (Altera DDR model is heavy)

module sim_psd_ddr_intrfc # (    
    parameter DDR_ADDR_WIDTH = 26,
    parameter DDR_DATA_WIDTH = 128
) (

input                       phy_clk,
input                       rst_n,
output                      local_init_done,
input  [DDR_ADDR_WIDTH-1:0] local_address,
input                       local_burstbegin,
output                      local_ready,
input                       local_read_req,
output [DDR_DATA_WIDTH-1:0] local_rdata,
output                      local_rdata_valid,
input                       local_write_req,
input  [DDR_DATA_WIDTH-1:0] local_wdata





endmodule





