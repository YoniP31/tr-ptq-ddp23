
module xbox_xlr_aa #(parameter NUM_MEMS=1,LOG2_LINES_PER_MEM=4)  (

  // XBOX memories interface

   // System Clock and Reset
   input clk,
   input rst_n, // asserted when 0

   // Accelerator XBOX mastered memories interface

   output logic [NUM_MEMS-1:0][LOG2_LINES_PER_MEM-1:0] xlr_mem_addr,  //  address per memory instance
   output logic [NUM_MEMS-1:0] [7:0][31:0] xlr_mem_wdata, // 32 bytes write data interface per memory instance
   output logic [NUM_MEMS-1:0]      [31:0] xlr_mem_be,    // 32 byte-enable mask per data byte per instance.
   output logic [NUM_MEMS-1:0]             xlr_mem_rd,    // read signal per instance.
   output logic [NUM_MEMS-1:0]             xlr_mem_wr,    // write signal per instance.
   input        [NUM_MEMS-1:0] [7:0][31:0] xlr_mem_rdata, // 32 bytes read data interface per memory instance

   // Command Status Register Interface
   input  [31:0][31:0] host_regs,                   // regs accelerator write data, reflecting registers content as most recently written by SW over APB
   input        [31:0] host_regs_valid_pulse,       // reg written by host (APB) (one per register)
                                                    
   output [31:0][31:0] host_regs_data_out,          // regs accelerator write data,  this is what SW will read when accessing the register
                                                    // provided that the register specific host_regs_valid_out is asserted
   output       [31:0] host_regs_valid_out,         // reg accelerator (one per register)

   input [18:0]        trig_soc_xmem_wr_addr,       // optional trigger, XBOX memory address accessed by SOC (processor/apb)
   input               trig_soc_xmem_wr             // optional trigger, validate actual SOC xmem wr access   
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


logic [31:0][7:0] font_line ; // sampled copy base font line

logic [31:0] xlrtr_cmd_info ; // will hold the command provided by the software.

logic [4:0] font_line_idx ;    // holds the line index to work on as provided bu the software.


//----------------------------------------------------------------------------------------

// A system verilog macro to calculate the relative memory address (in hardware terms) of an agreed location with the software
// `define XBOX_TCM_OFFSET_ADDR(mem_idx,line_idx,word_idx) (mem_idx*(2**LOG2_LINES_PER_MEM)*32)+(line_idx*32)+(word_idx*4)) // WRONG
`define XBOX_TCM_OFFSET_ADDR(mem_idx,line_idx,word_idx) (mem_idx*1024*32)+(line_idx*32)+(word_idx*4)) // CORRECT

enum {MEM0=0,MEM1=1,MEM2=2,MEM3=3,MEM4=4,MEM5=5,MEM6=6,MEM7=7} mem_idx ; // xbox memories reference indexing

// Enumerated type of different commands code
enum {GEN_CHAR=0,   // Place holder for accelertor command1
      CMD2_TBD=1    // Place holder for accelertor command2
     } xlrtr_cmd ;

//----------------------------------------------------------------------------------------

// State machine - states

enum {

   IDLE,            // Idle
   READ_CMD,        // Read the Command
   CMD_ACCESS,      // Extra cycle for xlrtr memory access input sample 
   CMD_SAMPLE,      // Extra cycle to sample command before using.
   CMD_SELECT,      // Decide what command to execute.
   READ_FONT_LINE,  // Read next font line
   WRITE_FONT_LINE, // write next font line    
   GEN_CHAR_DONE    // Char generation done

}  next_state,            // Next State
   current_state,         // Current State
   mem_access_state,      // The state relevant for current memory access, sampled from current state)
   mem_rdata_state ;      // The state relevant for current memory returned data,  sampled from current state)


// Notice: Since memory access is wrapped by sampling cycles , we sample states as follow
// next-state -> current_state ->  mem_access_state ->  mem_rdata_state 

//-----------------------------------------------------------------------------------------

// The accelerator sense the command address access by the software as a trigger to start acting. 
assign trig_detected = trig_soc_xmem_wr && (trig_soc_xmem_wr_addr==`XBOX_TCM_OFFSET_ADDR(2,0,0) ; // SW Writing to CMD word in TCM

always_comb begin
    
  to_mem = 0 ; // default all to avoid undesired latches , Notice this zeros the entired packed vector and its structures.
  
  next_state = current_state ; // Default
 
  case (current_state)
 
    IDLE : if (trig_detected) next_state = READ_CMD ;  // Waiting for a trigger event.       
  
    READ_CMD :  begin                 // Event was triggered, issuing a memory access to read the command code and information.
        to_mem[MEM2].addr  = 0 ;      // set line address of memory #2 to line 0
        to_mem[MEM2].rd    = 1 ;      // Assert the read request for memory zero.                  
        next_state = CMD_ACCESS ;     // Go to the access cycle in which the memory access address and rd are sampled.       
     end
     
    CMD_ACCESS: next_state = CMD_SAMPLE ;  // Allow the memory input sampling cycle.
    
    CMD_SAMPLE: next_state = CMD_SELECT ; // Allow the access memory output sampling which in this case is the command code

    CMD_SELECT: begin                     // Handle The command access returned value.
      if      (xlrtr_cmd==GEN_CHAR) next_state = READ_FONT_LINE ;     // Generate Charchter
      else if (xlrtr_cmd==CMD2_TBD) next_state = CMD2_TBD ;            // Place holder for future command 
    end
 
    READ_FONT_LINE: begin                  // Read the base font line fr subtraction.
       to_mem[MEM0].addr = font_line_idx ; // provide the base font line index.
       to_mem[MEM0].rd   = 1 ;             // Assert the memory read signals.       
       next_state  = READ_FONT_LINE  ;     // In next cycle we will issue the next-font line reading (this is piped with the base font access)       
    end
    
      
    WRITE_FONT_LINE: begin 
       to_mem[MEM0].addr  = 64 ;              // write back the difference line (a line on top of the buffers lines)        
       to_mem[MEM0].wr    = 1 ;               // assert the memory write signal                                        
       to_mem[MEM0].wdata = font_line ;       // provide the difference line to be written.                                  
       to_mem[MEM0].be    = 32'hffff_ffff  ;  // write data byte enable (bit per byte)
                                                                               
       next_state  = GEN_CHAR_DONE ;   // Go to the DONE stage.     
    end
    
    GEN_CHAR_DONE: begin                   // Report done status.
       to_mem[MEM0].addr  = 65 ;           // write back the status line (a line on top of the line difference line)    
       to_mem[MEM0].wr    = 1 ;            // assert the write signal.                                      
       to_mem[MEM0].wdata[2] = 1 ;         // Indicate done word         
       to_mem[MEM0].be   [2] = 4'b1111 ;   // byte enable (bit per byte) , writing only to the least significant word
               
       next_state  = IDLE ;      
    end
    
  endcase ;

end // always_comb

// States machine sequential
always @(posedge clk, negedge rst_n) begin
   if (!rst_n) current_state <= 0 ;  // Reset
   else current_state <= next_state ; // Sample
end

//------------------------------------------------------------------------------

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
        mem_access_state  <= 0 ;
        mem_rdata_state   <= 0 ;
        xlrtr_cmd_info    <= 0 ;
        font_line         <= 0 ;

     end
     else begin             
        case (mem_rdata_state)         
          READ_CMD: begin
            xlrtr_cmd_info <= from_mem[MEM0].rdata[1] ; 
            xlrtr_cmd      <= from_mem[MEM0].rdata[0] ;             
          end           
          READ_FONT_LINE: font_line <= from_mem[MEM0].rdata ;
      
        endcase ;          
        mem_access_state <= current_state ;  
        mem_rdata_state <= mem_access_state ;
     end     
end

// Just for code readability
assign font_line_idx = xlrtr_cmd_info ; 

//--------------------------------------------------------------------------

assign host_regs_data_out  = 0 ; // Currently not in use for this accelerator                      
assign host_regs_valid_out = 0 ; // Currently not in use for this accelerator

//--------------------------------------------------------------------------




endmodule