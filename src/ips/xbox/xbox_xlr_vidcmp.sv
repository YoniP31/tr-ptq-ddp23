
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
   input  [NUM_MEMS-1:0] [7:0][31:0]       xlr_mem_rdata, // 32 bytes read data interface per memory instance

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

// Capture sha256_transform state loaded trigger 
// detect: complition of "for (int itr_idx=0;itr_idx<8;itr_idx++) s[itr_idx] = state[itr_idx] ;"
// s = mem_inst1_words_vec + 8 ; 

logic state_in_updated_trig ;        // State updated trigger
logic state_mem_access ;             // Accessing State
logic state_mem_access_s ;           // Accessing State sampled
logic wr_back_XLRTR_T2 ;         // Write back to memory some results for SW to read.
  
// xbox memory access pre sampled ports
logic [NUM_MEMS-1:0][LOG2_LINES_PER_MEM-1:0] mem_addr;  //  address per memory instance  
logic [NUM_MEMS-1:0] [7:0][31:0] mem_wdata; // 32 bytes write data interface per memory instance
logic [NUM_MEMS-1:0] [7:0][3:0]  mem_be;    // byte-enable bute mask per word per instance.
logic [NUM_MEMS-1:0]             mem_rd;    // read signal per instance.
logic [NUM_MEMS-1:0]             mem_wr;    // write signal per instance.

logic [7:0][31:0] s ; // sampled copy of the transform local state as written to the xbox memory

logic [31:0] XLRTR_CH ;

logic [3:0][7:0] data ;  // Current iteration data, represented in bytes
logic [31:0] m_crnt   ;  // Current iteration m[itr_idx]
logic [63:0][31:0] m  ;  // memorized prev m[itr_idx]

logic [5:0] itr_idx ; // iterration index 0 to 63
//----------------------------------------------------------------------------------------

// HASH256 'k' constant table

localparam logic [0:63][31:0] k =
{
32'h428a2f98,32'h71374491,32'hb5c0fbcf,32'he9b5dba5,32'h3956c25b,32'h59f111f1,32'h923f82a4,32'hab1c5ed5,
32'hd807aa98,32'h12835b01,32'h243185be,32'h550c7dc3,32'h72be5d74,32'h80deb1fe,32'h9bdc06a7,32'hc19bf174,
32'he49b69c1,32'hefbe4786,32'h0fc19dc6,32'h240ca1cc,32'h2de92c6f,32'h4a7484aa,32'h5cb0a9dc,32'h76f988da,
32'h983e5152,32'ha831c66d,32'hb00327c8,32'hbf597fc7,32'hc6e00bf3,32'hd5a79147,32'h06ca6351,32'h14292967,
32'h27b70a85,32'h2e1b2138,32'h4d2c6dfc,32'h53380d13,32'h650a7354,32'h766a0abb,32'h81c2c92e,32'h92722c85,
32'ha2bfe8a1,32'ha81a664b,32'hc24b8b70,32'hc76c51a3,32'hd192e819,32'hd6990624,32'hf40e3585,32'h106aa070,
32'h19a4c116,32'h1e376c08,32'h2748774c,32'h34b0bcb5,32'h391c0cb3,32'h4ed8aa4a,32'h5b9cca4f,32'h682e6ff3,
32'h748f82ee,32'h78a5636f,32'h84c87814,32'h8cc70208,32'h90befffa,32'ha4506ceb,32'hbef9a3f7,32'hc67178f2
};

//-------------------------------------------------------------------------------------------------

`define XBOX_TCM_OFFSET_ADDR(mem_idx,line_idx,word_idx) (mem_idx*1024*32)+(line_idx*32)+(word_idx*4))

assign state_in_updated_trig = trig_soc_xmem_wr && (trig_soc_xmem_wr_addr==`XBOX_TCM_OFFSET_ADDR(1,0,6) ; // SW Writing to CMD word in TCM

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
     mem_addr[0]  = 0 ; // read the =first 256b line of the  XBOX memory #0
     mem_rd  [0]  = 1 ;  
     mem_addr[1]  = 0 ; // To get command (currently also delivers m[itr_idx])
     mem_rd  [1]  = 1 ;  

  end
  
  else if (wr_back_XLRTR_T2) begin 
     mem_addr [1]    = 0 ; // write the first 256b line of the second memory
     mem_wr   [1]    = 1 ;  
     mem_wdata[1][0] = XLRTR_CH ; // place in word [0] of memory [1] data input.
     mem_wdata[1][7] = 1 ;        // Indicate DONE at  XLRTR_TCM_STATUS agreed location
     mem_be   [1][0] = 4'b1111 ;  
     mem_be   [1][7] = 4'b1111 ;       
  end
  
end // always_comb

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

// sample the memory access returned state a cycle after access issued
always @(posedge clk, negedge rst_n) begin
   if (!rst_n) begin
     s                    <= 0 ;
     state_mem_access     <= 0 ;
     state_mem_access_s   <= 0 ;
     wr_back_XLRTR_T2     <= 0 ; 
     data                 <= 0 ; 
   end else begin
     state_mem_access     <= state_in_updated_trig ;
     state_mem_access_s   <= state_mem_access ;   // indicates data returned from m emory
     wr_back_XLRTR_T2     <= state_mem_access_s ; // write grp1 resuks cycle after read    

     if (state_mem_access_s) begin
        s    <= xlr_mem_rdata[0] ; // Get data output of xbox memory #0
        data <= xlr_mem_rdata[1][6] ;
     end

   end
end

// other sequential

always @(posedge clk, negedge rst_n) begin
   if (!rst_n) begin
     itr_idx <= 0 ;
     m       <= 0 ;     
   end else begin
     if (wr_back_XLRTR_T2) begin
       itr_idx[5:0] <= itr_idx+1 ; //  0 to 63 , wraparound at (63+1)->0
       m[itr_idx]   <= m_crnt ;
     end
   end
end

//--------------------------------------------------------------------------

assign host_regs_data_out  = 0 ; // Currently not in use for this accelerator                      
assign host_regs_valid_out = 0 ; // Currently not in use for this accelerator

//--------------------------------------------------------------------------

// ACCELERATION - Combinatorial part

//#define ROTRIGHT(a,b) (((a) >> (b)) | ((a) << (32-(b))))
function [31:0] ROTRIGHT(input [31:0] a, input [4:0] b);
  ROTRIGHT = (((a) >> (b)) | ((a) << (32-(b)))) ;
endfunction

//#define CH(x,y,z)  (((x) & (y)) ^ (~(x) & (z)))
function [31:0] CH(input [31:0] x,y,z);
 CH = ((x) & (y)) ^ (~(x) & (z)) ; ;
endfunction

//------------------------------------------------------------------------------------------------------------------------------------------------------

assign XLRTR_CH = CH(s[4],s[5],s[6]);

//--------------------------------------------------------------------------


endmodule
