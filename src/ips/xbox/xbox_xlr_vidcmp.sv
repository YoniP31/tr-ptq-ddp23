
module xbox_xlr_vidcmp #(parameter NUM_MEMS=1,LOG2_LINES_PER_MEM=4)  (

  // XBOX memories interface

   // System Clock and Reset
   input clk,
   input rst_n, // asserted when 0

   // Accelerator XBOX mastered memories interface

   output logic [NUM_MEMS-1:0][LOG2_LINES_PER_MEM-1:0] xlr_mem_addr,  //  line address per memory instance
   output logic [NUM_MEMS-1:0] [7:0][31:0] xlr_mem_wdata, // 32 bytes write data interface per memory instance
   output logic [NUM_MEMS-1:0]      [31:0] xlr_mem_be,    // 32 byte-enable mask per data byte per instance.
   output logic [NUM_MEMS-1:0]             xlr_mem_rd,    // read signal per instance.
   output logic [NUM_MEMS-1:0]             xlr_mem_wr,    // write signal per instance.
   input  [NUM_MEMS-1:0] [7:0][31:0]       xlr_mem_rdata, // / bytes read data interface per memory instance

   // Command Status Register Interface (Currently not used in this accelerator)
   input  [31:0][31:0] host_regs,                   // regs accelerator write data, reflecting registers content as most recently written by SW over APB
   input        [31:0] host_regs_valid_pulse,       // reg written by host (APB) (one per register)
                                                    
   output [31:0][31:0] host_regs_data_out,          // regs accelerator write data,  this is what SW will read when accessing the register
                                                    // provided that the register specific host_regs_valid_out is asserted
   output       [31:0] host_regs_valid_out,         // reg accelerator (one per register)

   // TCM access tiggering interface
   input [18:0]        trig_soc_xmem_wr_addr,       // optional trigger, XBOX memory address accessed by SOC (processor/apb)
   input               trig_soc_xmem_wr             // optional trigger, validate actual SOC xmem wr access   
) ;

//---------------------------------------------------------------


logic state_in_updated_trig ;        // State updated trigger
logic state_mem_get_cmd ;            // State updated command
logic state_mem_access_bf_line ;     // Accessing State
logic state_mem_access_nf_line ;     // Accessing State sampled
logic state_wr_back_diff_line ;      // Write back to memory difff line
logic state_wr_back_status ;         // Write back to memory difff line

  
// xbox memory access pre sampled ports
logic [NUM_MEMS-1:0][LOG2_LINES_PER_MEM-1:0] mem_addr;  //  address per memory instance  
logic [NUM_MEMS-1:0] [7:0][31:0] mem_wdata; // 32 bytes write data interface per memory instance
logic [NUM_MEMS-1:0] [7:0][3:0]  mem_be;    // byte-enable bute mask per word per instance.
logic [NUM_MEMS-1:0]             mem_rd;    // read signal per instance.
logic [NUM_MEMS-1:0]             mem_wr;    // write signal per instance.

logic [31:0][7:0]  bf_line ; // sampled copy base frame line
logic [31:0][7:0]  nf_line ; // sampled copy next frame line
logic [31:0][7:0]  diff_line ; // calculated diffrence line

logic [4:0] cmp_line_idx ;


//----------------------------------------------------------------------------------------

`define XBOX_TCM_OFFSET_ADDR(mem_idx,line_idx,word_idx) (mem_idx*(2**LOG2_LINES_PER_MEM)*32)+(line_idx*32)+(word_idx*4))

assign trig_detected = trig_soc_xmem_wr && (trig_soc_xmem_wr_addr==`XBOX_TCM_OFFSET_ADDR(0,65,0) ; // SW Writing to CMD word in TCM

always_comb begin
  
  // default all to avoid undesired latches
  mem_addr  = 0 ;
  mem_wdata = 0 ;
  mem_be    = 0 ;
  mem_rd    = 0 ;
  mem_wr    = 0 ;
 
  // Upon trigger we want to read the trnsformation initial state vector 
  // into the accelerator for immidiate local access.

  if (state_in_updated_trig) begin
     // We want to access the second line (xmem addr 0) of the second memory (idx #1)
     // where we agreed with SW to locate the transorm state     
     mem_addr[0]  = 65 ; // read the command
     mem_rd  [0]  = 1 ;  
  end
  
 
  if (state_mem_access_bf_line) begin
     mem_addr[0] = cmp_line_idx ; 
     mem_rd  [0] = 1 ;  
  end
 
  if (state_mem_access_nf_line) begin
     mem_addr[0] = 32 + cmp_line_idx ; 
     mem_rd  [0] = 1 ;  
  end

  else if (state_wr_back_diff_line) begin 
     mem_addr [0] = 64 ; // write back the diffrence line
     mem_wr   [0] = 1 ;  
     mem_wdata[0] = diff_line ; // place in word [0] of memory [1] data input.
     mem_be   [0] = 32'hffff_ffff  ;  // byte enable (bit per byte)       
  end

  else if (state_wr_back_status) begin 
     mem_addr [0] = 65 ; // write back the diffrence line
     mem_wr   [0] = 1 ;  
     mem_wdata[0][1] = 1 ;  // Indicate done
     mem_be   [0][0] = 1 ;  // byte enable (bit per byte)       
  end

end // always_comb

//------------------------------------------------------------------------------

// xbox memory access seq logic
always @(posedge clk, negedge rst_n) begin
   if (!rst_n) begin
     xlr_mem_addr   <= 0 ;
     xlr_mem_wdata  <= 0 ;
     xlr_mem_be     <= 0 ;
     xlr_mem_rd     <= 0 ;
     xlr_mem_wr     <= 0 ;
   end else begin
     xlr_mem_addr   <= mem_addr ;   
     xlr_mem_wdata  <= mem_wdata ;
     xlr_mem_be     <= mem_be    ;
     xlr_mem_rd     <= mem_rd    ;
     xlr_mem_wr     <= mem_wr    ;
   end
end

// Simple State machine
always @(posedge clk, negedge rst_n) begin

   if (!rst_n) begin
      
      state_mem_get_cmd        <= 0 ;            
      state_mem_access_bf_line <= 0 ;     
      state_mem_access_nf_line <= 0 ;    
      state_wr_back_diff_line  <= 0 ;       
      state_wr_back_status     <= 0 ;         

   end else begin
  
      state_mem_get_cmd        <= trig_detected ;            
      state_mem_access_bf_line <= state_mem_get_cmd ;     
      state_mem_access_nf_line <= state_mem_access_bf_line ;    
      state_wr_back_diff_line  <= state_mem_access_nf_line ;       
      state_wr_back_status     <= state_wr_back_diff_line ;         

     if (state_mem_get_cmd) begin
        cmp_line_idx <= xlr_mem_rdata[0][65][0] ;

     end

   end
end

//--------------------------------------------------------------------------

always @(posedge clk, negedge rst_n) begin
   if (!rst_n) begin      
      cmp_line_idx <= 0 ;            
   end else begin 
     if (state_mem_get_cmd) begin
        cmp_line_idx <= xlr_mem_rdata[0][65][0] ;
     end
   end
end



//--------------------------------------------------------------------------


// ACCELERATION - Combinatorial part

int i ;
always_comb begin
  for (int i=0;i<32;i=i+1) begin: sub
      diff_line[i] = nf_line[i] - bf_line[i] ;
   end
end

//--------------------------------------------------------------------------

assign host_regs_data_out  = 0 ; // Currently not in use for this accelerator                      
assign host_regs_valid_out = 0 ; // Currently not in use for this accelerator

//--------------------------------------------------------------------------

endmodule


