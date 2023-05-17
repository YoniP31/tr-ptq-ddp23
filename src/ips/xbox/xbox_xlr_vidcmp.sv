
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

   // TCM access triggering interface
   input [18:0]        trig_soc_xmem_wr_addr,       // optional trigger, XBOX memory address accessed by SOC (processor/apb)
   input               trig_soc_xmem_wr             // optional trigger, validate actual SOC xmem wr access   
) ;

//---------------------------------------------------------------
  
// xbox memory access pre sampled ports
logic [NUM_MEMS-1:0][LOG2_LINES_PER_MEM-1:0] mem_addr;  //  address per memory instance  
logic [NUM_MEMS-1:0] [7:0][31:0] mem_wdata; // 32 bytes write data interface per memory instance
logic [NUM_MEMS-1:0] [7:0][3:0]  mem_be;    // byte-enable bute mask per word per instance.
logic [NUM_MEMS-1:0]             mem_rd;    // read signal per instance.
logic [NUM_MEMS-1:0]             mem_wr;    // write signal per instance.

logic [31:0][7:0]  bf_line ; // sampled copy base frame line
logic [31:0][7:0]  nf_line ; // sampled copy next frame line
logic [31:0][7:0]  diff_line ; // calculated difference line

logic [4:0] cmp_line_idx ;


//----------------------------------------------------------------------------------------

`define XBOX_TCM_OFFSET_ADDR(mem_idx,line_idx,word_idx) (mem_idx*(2**LOG2_LINES_PER_MEM)*32)+(line_idx*32)+(word_idx*4))

//----------------------------------------------------------------------------------------

// State machine - states

enum {

   IDLE,       // Idle
   READ_CMD,   // Read the Command
   CMD_ACCESS, // Extra cycle for xlrtr memory access input sample 
   CMD_SAMPLE, // Extra cycle to sample command before using.
   READ_BF,    // Read the base frame line    
   READ_NF,    // Read the next frame line
   NF_ACCESS,  // Extra cycle for xlrtr memory access input sample 
   NF_SAMPLE,  // Extra cycle to sample nf_line before using.
   WRITE_DIFF, // Write back the diff line
   WRITE_DONE  // Write back Done Status

} current_state, next_state, mem_rd_state, mem_rdata_state ;

//-----------------------------------------------------------------------------------------


assign trig_detected = trig_soc_xmem_wr && (trig_soc_xmem_wr_addr==`XBOX_TCM_OFFSET_ADDR(0,65,0) ; // SW Writing to CMD word in TCM

always_comb begin
  
  // default all to avoid undesired latches
  mem_addr  = 0 ;
  mem_wdata = 0 ;
  mem_be    = 0 ;
  mem_rd    = 0 ;
  mem_wr    = 0 ;
  
  next_state = current_state ; // Default
 
  case (current_state)
 
    IDLE :  begin
        if (trig_detected) next_state = READ_CMD ;        
    end
  
    READ_CMD :  begin
        mem_addr[0]  = 65 ; 
        mem_rd  [0]  = 1 ; 
        next_state = CMD_ACCESS ;        
     end
     
    CMD_ACCESS: next_state = CMD_SAMPLE ;  
    
    CMD_SAMPLE: next_state = READ_BF ;  
       
    READ_BF: begin
       mem_addr[0] = cmp_line_idx ; 
       mem_rd  [0] = 1 ; 
       next_state  = READ_NF ;         
    end
    
    READ_NF: begin // Also BF Access
       mem_addr[0] = cmp_line_idx+32 ; 
       mem_rd  [0] = 1 ;
       next_state  = NF_ACCESS ;         
    end
    
    NF_ACCESS: begin    
        next_state = NF_SAMPLE ;  
    end
    
    NF_SAMPLE: next_state = WRITE_DIFF ;  

      
    WRITE_DIFF: begin 
       mem_addr [0] = 64 ; // write back the difference line
       mem_wr   [0] = 1 ;  
       mem_wdata[0] = diff_line ;       
       mem_be   [0] = 32'hffff_ffff  ;  // byte enable (bit per byte)
       next_state  = WRITE_DONE ;        
    end
    
    WRITE_DONE: begin 
       mem_addr [0] = 65 ; // write back the difference line
       mem_wr   [0] = 1 ; 
       mem_wdata[0][1] = 1 ;        // Indicate done word
       mem_be   [0][1] = 4'b1111 ;  // byte enable (bit per byte) 
       next_state  = IDLE ;        
    end
    
  endcase ;

end // always_comb

// States machine sequential
always @(posedge clk, negedge rst_n) begin
   if (!rst_n) current_state <= 0 ;
   else current_state <= next_state ;
end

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

//--------------------------------------------------------------------------

// Sample memory output 

always @(posedge clk, negedge rst_n) begin
     if (!rst_n) begin
        mem_rd_state    <= 0 ;
        mem_rdata_state <= 0 ;
        cmp_line_idx    <= 0 ;
        bf_line         <= 0 ;
        nf_line         <= 0 ;
     end
     else begin             
        case (mem_rdata_state)         
          READ_CMD: cmp_line_idx <= xlr_mem_rdata[0][0] ;                
          READ_BF:  bf_line      <= xlr_mem_rdata[0] ;    
          READ_NF:  nf_line      <= xlr_mem_rdata[0] ;          
        endcase ;          
        mem_rd_state <= current_state ;  
        mem_rdata_state <= mem_rd_state ;
     end     
end

//--------------------------------------------------------------------------

// ACCELERATION - Commbinatorial part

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


