
module xbox_xlr_vidcmp #(parameter NUM_MEMS=1,LOG2_LINES_PER_MEM=4)  (

  // XBOX memories interface

   // System Clock and Reset
   input clk,
   input rst_n, // asserted when 0

   // Accelerator XBOX mastered memories interface - DO NOT TOUCH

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
   input               trig_soc_xmem_wr             // optional trigger, validate actual SOC mem write access   
) ;

//---------------------------------------------------------------

// XBOX memories interface types. - DO NOT TOUCH

// Interface to memory of address in case of read and write, 
//  and data with byte enable in case of write.
typedef struct packed {

  logic [LOG2_LINES_PER_MEM-1:0] addr;  //  address per memory instance  
  logic [7:0][31:0] wdata; // 32 bytes write data interface per memory instance
  logic [7:0][3:0]  be;    // byte-enable bute mask per word per instance.
  logic             rd;    // read signal per instance.
  logic             wr;    // write signal per instance.

} to_mem_t ;

// Interface of data returned from memory  
typedef struct packed {logic [7:0][31:0] rdata; } from_mem_t ; // type of read data returned from memory.

//----------------------------------------------------------------

// Memory access busses.

to_mem_t   [NUM_MEMS-1:0] to_mem ;   // xbox to-memory access pre-sampled ports
from_mem_t [NUM_MEMS-1:0] from_mem ; // xbox from memory access  pre-sampled ports

// by this we 'cast' the xlr_mem_rdata as defined in the interface to the above 'from_mem' vector structure.
assign from_mem = xlr_mem_rdata ; 


//----------------------------------------------------------------


logic [31:0][7:0]  bf_line ; // sampled copy base frame line
logic [31:0][7:0]  nf_line ; // sampled copy next frame line
logic [31:0][7:0]  diff_line; // calculated difference line
logic [31:0][7:0]  diff_line_s ; // Sampled recent diff line, to avoid fetching again from memory for further calculations.


logic [31:0] xlrtr_cmd_info ; // will hold the command provided by the software.

logic [4:0] cmp_line_idx ;    // holds the line index to work on as provided bu the software.

// Proposed variables to be used by the num zero count accelerator. 
logic [4:0] ncz_start_idx ;   // holds the number of counted zeros as provided by the software.
logic [5:0] num_cz  ;         // Number of detected zero counts to be returned to the software.
                              // Notice value can be 32, need 4 bits !!! // TODO - USE FOR ZERO COUNT RESULT  

//----------------------------------------------------------------------------------------

// A system verilog macro to calculate the relative memory address (in hardware terms) of an agreed location with the software
// `define XBOX_TCM_OFFSET_ADDR(mem_idx,line_idx,word_idx) (mem_idx*(2**LOG2_LINES_PER_MEM)*32)+(line_idx*32)+(word_idx*4)) // WRONG
# define XBOX_TCM_ADDR(mem_idx, line_idx, word_idx) (XBOX_TCM_BASE_ADDR+(mem_idx*1024 *32)+(line_idx*32)+(word_idx*4)) // CORRECTED

enum {MEM0=0,MEM1=1,MEM2=2,MEM3=3,MEM4=4,MEM5=5,MEM6=6,MEM7=7} mem_idx ; // xbox memories reference indexing

// Command types indexing.
enum {XLRTR_SUB_CMD=0,   // Subtract lines command
      XLRTR_CNZ_CMD=1    // Count Zeros Command
     } xlrtr_cmd ;

//----------------------------------------------------------------------------------------

// State machine - states

enum {

   IDLE,       // Idle
   READ_CMD,   // Read the Command
   CMD_ACCESS, // Extra cycle for xlrtr memory access input sample 
   CMD_SAMPLE, // Extra cycle to sample command before using.
   CMD_SELECT, // Decide what command to execute.
   READ_BF,    // Read the base frame line    
   READ_NF,    // Read the next frame line
   NF_ACCESS,  // Extra cycle for xlrtr memory access input sample 
   NF_SAMPLE,  // Extra cycle to sample nf_line before using.
   WRITE_DIFF, // Write back the diff line
   WRITE_DONE,  // Write back Done Status
   CNT_ZEROS    // Count zeros acceleration

}  next_state,            // Next State
   current_state,         // Current State
   mem_access_state,      // The state relevant for current memory access, sampled from current state)
   mem_rdata_state ;      // The state relevant for current memory returned data,  sampled from current state)


// Notice: Since memory access is wrapped by sampling cycles , we sample states as follow
// next-state -> current_state ->  mem_access_state ->  mem_rdata_state 

//-----------------------------------------------------------------------------------------

// The accelerator sense the command address access by the software as a trigger to start acting. 
assign trig_detected = trig_soc_xmem_wr && (trig_soc_xmem_wr_addr==`XBOX_TCM_OFFSET_ADDR(0,65,0) ; // SW Writing to CMD word in TCM

always_comb begin
    
  to_mem = 0 ; // default all to avoid undesired latches , Notice this zeros the entired packed vector and its structures.
  
  next_state = current_state ; // Default
 
  case (current_state)
 
    IDLE : if (trig_detected) next_state = READ_CMD ;  // Waiting for a triiger event.       
  
    READ_CMD :  begin                 // Event was triggered, issuing a memory access to read the command code and information.
        to_mem[MEM0].addr  = 65 ;     // set line address of memory #0 to line 65
        to_mem[MEM0].rd    = 1 ;      // Assert the read request for memory zero.                  
        next_state = CMD_ACCESS ;     // Go to the access cycle in which the memory access address and rd are sampled.       
     end
     
    CMD_ACCESS: next_state = CMD_SAMPLE ;  // Allow the memory input sampling cycle.
    
    CMD_SAMPLE: next_state = CMD_SELECT ; // Allow the access memory output sampling which in this case is the command code

    CMD_SELECT: begin                     // Handle The command access returned value.
      if      (xlrtr_cmd==XLRTR_SUB_CMD) next_state = READ_BF ;      // In case of the Subtraction command.
      else if (xlrtr_cmd==XLRTR_CNZ_CMD) next_state = CNT_ZEROS ;    // In case of the Zero count command. 
    end
 
    READ_BF: begin     // Read the base frame line fr subtraction.
       to_mem[MEM0].addr = cmp_line_idx ; // provide the base frame line index.
       to_mem[MEM0].rd   = 1 ;            // Assert the memory read signals. 
       
      next_state  = READ_NF ;             // In next cycle we will issue the next-frame line reading (this is piped with the base frame access)       
    end
    
    READ_NF: begin // Also BF Access
       to_mem[MEM0].addr = cmp_line_idx+32 ; // provide the next frame line index, which is 32 lines above the base frame.
       to_mem[MEM0].rd   = 1 ;               // Assert the memory read signals. 
       
       next_state  = NF_ACCESS ;             // Go to Next frame access stage (memory input sampling)
    end
    
    NF_ACCESS: begin    
        next_state = NF_SAMPLE ;            // Go to Next frame sample stage (memory output sampling)
    end
    
    NF_SAMPLE: next_state = WRITE_DIFF ;    // Go to the line difference write back calculation stage.

      
    WRITE_DIFF: begin 
       to_mem[MEM0].addr  = 64 ; // write back the difference line (a line on top of the buffers lines)        
       to_mem[MEM0].wr    = 1 ;  // assert the memory write signal                                        
       to_mem[MEM0].wdata = diff_line ;  // provide the difference line to be written.                                  
       to_mem[MEM0].be    = 32'hffff_ffff  ;  // write data byte enable (bit per byte)
                                                                               
       next_state  = WRITE_DONE ;   // Go to the DONE stage.     
    end
    
    WRITE_DONE: begin  // Report done status.
       to_mem[MEM0].addr  = 65 ; // write back the status line (a line on top of the line difference line)    
       to_mem[MEM0].wr    = 1 ;  // assert the write signal.                                      
       to_mem[MEM0].wdata[2] = 1 ;        // Indicate done word         
       to_mem[MEM0].be   [2] = 4'b1111 ;  // byte enable (bit per byte) , writing only to the least significant word
       
       // TODO COUNT ZERO XLRTR WRITE RESULT HERE
        
       next_state  = IDLE ;      
    end
    
    CNT_ZEROS : begin 
    
     // YOUR COUNT ZERO ACCELERATION HANDLING STARTS HERE
     next_state  = WRITE_DONE ;   
     // Number of consecutive zeros in line starting from given index within line
     
     // provide the num_cz return result in XLRTR_TCM_CMD_INFO 
     // Returned result to SW can also be provided by XLRTR_TCM_CMD_INFO
     // You can assume that operation is performed on recent diff line which is sampled intp diff_line_s  
     // meaning no need to fetch diff line from memory.
     // Notice you can write done status and result at same cycle, or you can add a a WRITE_CNZ state
     // Notice that if counting works we might not need to write back the diff line at all
       
    end
    
    
  endcase ;

end // always_comb

// States machine sequential
always @(posedge clk, negedge rst_n) begin
   if (!rst_n) current_state <= 0 ;  // Reset
   else current_state <= next_state ; // Sample
end

//------------------------------------------------------------------------------

// Sample recent diff_line to avoid fetching again from memory for further calculations.

always @(posedge clk, negedge rst_n) begin
   if (!rst_n) begin
     diff_line_s <= 0 ; // Reset 
   end else begin
     if (current_state==WRITE_DIFF) diff_line_s <= diff_line ; // Sample
   end
end


//-------------------------------------------------------------------------------

// xbox memory access input sampling seq logic - DO NOT TOUCH!
always @(posedge clk, negedge rst_n) begin
   if (!rst_n) begin
     xlr_mem_addr   <= 0 ;
     xlr_mem_wdata  <= 0 ;
     xlr_mem_be     <= 0 ;
     xlr_mem_rd     <= 0 ;
     xlr_mem_wr     <= 0 ;
   end else begin
     xlr_mem_addr [MEM0]  <= to_mem[MEM0].addr ;   
     xlr_mem_wdata[MEM0]  <= to_mem[MEM0].wdata ;
     xlr_mem_be   [MEM0]  <= to_mem[MEM0].be    ;
     xlr_mem_rd   [MEM0]  <= to_mem[MEM0].rd    ;
     xlr_mem_wr   [MEM0]  <= to_mem[MEM0].wr    ;
   end
end

//--------------------------------------------------------------------------

// Sample memory output - DO NOT TOUCH

always @(posedge clk, negedge rst_n) begin
     if (!rst_n) begin
        mem_access_state    <= 0 ;
        mem_rdata_state <= 0 ;
        xlrtr_cmd_info  <= 0 ;
        bf_line         <= 0 ;
        nf_line         <= 0 ;
     end
     else begin             
        case (mem_rdata_state)         
          READ_CMD: begin
            xlrtr_cmd_info <= from_mem[MEM0].rdata[1] ; 
            xlrtr_cmd      <= from_mem[MEM0].rdata[0] ;             
          end           
          READ_BF:  bf_line      <= from_mem[MEM0].rdata ;
          READ_NF:  nf_line      <= from_mem[MEM0].rdata ;       
        endcase ;          
        mem_access_state <= current_state ;  
        mem_rdata_state <= mem_access_state ;
     end     
end

// Just for code readability
assign cmp_line_idx = xlrtr_cmd_info ; 



//--------------------------------------------------------------------------

// DIFF ACCELERATION - Commbinatorial part

int i ;
always_comb begin
  diff_line = 0 ; // always default outputs at comb
  for (int i=0;i<32;i=i+1) begin: sub
      diff_line[i] = nf_line[i] - bf_line[i] ;
   end
end

//----------------------------------------------------------------------------


// TODO COUNT ZERO acceleration- Commbinatorial part


//--------------------------------------------------------------------------

assign host_regs_data_out  = 0 ; // Currently not in use for this accelerator                      
assign host_regs_valid_out = 0 ; // Currently not in use for this accelerator

//--------------------------------------------------------------------------

endmodule


