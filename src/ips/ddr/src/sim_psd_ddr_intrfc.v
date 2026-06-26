
// Pseudo DDR interface for supporting for fast simulation. (Altera DDR model is heavy)

module sim_psd_ddr_intrfc # (    
    parameter DDR_ADDR_WIDTH = 26,
    parameter DDR_DATA_WIDTH = 128
) (

input                            phy_clk,
input                            rst_n,
output                           local_init_done,
input      [DDR_ADDR_WIDTH-1:0]  local_address,
input                            local_burstbegin,
output reg                       local_ready,
input                            local_read_req,
output reg [DDR_DATA_WIDTH-1:0]  local_rdata,
output reg                       local_rdata_valid,
input                            local_write_req,
input       [DDR_DATA_WIDTH-1:0] local_wdata

) ;
assign local_init_done  = 1 ; // Pseudo always fast init done

localparam DDR_DEPTH = 2**DDR_ADDR_WIDTH ; // Number of DDR memory lines each of  DDR_DATA_WIDTH

reg [DDR_DATA_WIDTH-1:0] mem [DDR_DEPTH-1:0] ;

// Preload DDR from a $readmemh hex file at simulation time 0.
// Activated by +define+SIM_PRELOAD_DDR passed to xrun.
// File path is relative to the simulation working directory;
// app_src_dir/ is a symlink created by sim.make pointing to the app source dir.
// This bypasses UART-based weight loading entirely — the CPU sees weights
// already present in DDR when it starts executing.
`ifdef SIM_PRELOAD_DDR
// Zero the modelled DDR region first, THEN overlay the hex image.  This is
// essential: load_from_ddr can address mem lines that the hex file never wrote
// (e.g. one line past a tensor due to the +16 burst pre-increment).  Without a
// definite reset value those reads return X, the X propagates into the CPU and
// trips the "branch decision is X" assertion in riscv_id_stage.  Zeroing makes
// every unmapped read a clean 0 instead of X.
//
// Only the populated region (+ generous margin) is cleared so elaboration stays
// fast; DDR_PRELOAD_ZERO_LINES covers the ~5.7 MB weight image with headroom.
localparam integer DDR_PRELOAD_ZERO_LINES = 1024*1024; // 16 MB of 128-bit lines
integer _ddr_init_i;
initial begin
    for (_ddr_init_i = 0; _ddr_init_i < DDR_PRELOAD_ZERO_LINES; _ddr_init_i = _ddr_init_i + 1)
        mem[_ddr_init_i] = {DDR_DATA_WIDTH{1'b0}};
    $readmemh("app_src_dir/ddr_sim_mem.hex", mem);
    $display("sim_psd_ddr_intrfc: DDR zeroed (%0d lines) + preloaded from app_src_dir/ddr_sim_mem.hex",
             DDR_PRELOAD_ZERO_LINES);
end
`endif

// local_address is a BYTE address (ddr_lib increments it by 16 per 128-bit
// word).  mem[] is an array of 128-bit words, so index by the word number
// (byte address >> 4).  Without this shift, consecutive words would land 16
// indices apart and $readmemh's dense (word-indexed) image would not line up
// with where the controller reads — high addresses would fall outside the
// loaded region and read as 0.  Store and load use the same shift, so the
// existing store/load round-trip tests (dma_test, hello_ddr) are unaffected.
wire [DDR_ADDR_WIDTH-1:0] mem_word_idx = local_address >> 4 ;

always @(posedge phy_clk or negedge rst_n) begin

   if (!rst_n) begin
       local_ready <= 0 ;
       local_rdata_valid <= 0 ;

   end else begin

       if (local_write_req) begin
         mem[mem_word_idx] <= local_wdata ;
         local_ready <= 1 ;
       end else begin
         local_ready <= 0 ;
       end

       if (local_read_req) begin
         local_rdata <= mem[mem_word_idx]  ;
         local_rdata_valid <= 1 ;
       end else begin
         local_rdata_valid <= 0 ;
       end

   end

end


endmodule





