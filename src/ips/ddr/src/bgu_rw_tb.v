

`timescale 1 ps/1 ps



module ddr2_64bit_example_top_tb () ;

	reg sys_clk ;
	reg sys_rst_n ;

	wire [1:0]	mem_odt;
	wire [1:0]	mem_cs_n;
	wire [1:0]	mem_cke;
	wire [13:0]	mem_addr;
	wire [2:0]	mem_ba;
	wire 	    mem_ras_n;
	wire 	    mem_cas_n;
	wire 	    mem_we_n;
	wire [7:0]	mem_dm;
	wire [1:0]	mem_clk;
	wire [1:0]	mem_clk_n;
	wire [63:0]	mem_dq;
	wire [7:0]	mem_dqs;
	wire 	    ddr_led;
    wire        ddr_LED1;	

localparam SYS_CLK_PERIOD_NS = 100;
localparam SYS_CLK_PERIOD_PS = (SYS_CLK_PERIOD_NS*1000);

ddr2_sodimm ddr2_sodimm (     // DDR interface unit on DUT

	   .clk(sys_clk),
	   .rst_n(sys_rst_n),
	   
	   .mem_odt    ( mem_odt   ),  // output
	   .mem_cs_n   ( mem_cs_n  ),  // output
	   .mem_cke    ( mem_cke   ),  // output
	   .mem_addr   ( mem_addr  ),  // output
	   .mem_ba     ( mem_ba    ),  // output
	   .mem_ras_n  ( mem_ras_n ),  // output
	   .mem_cas_n  ( mem_cas_n ),  // output
	   .mem_we_n   ( mem_we_n  ),  // output
	   .mem_dm     ( mem_dm    ),  // output
                               
	   .mem_clk    ( mem_clk   ),  // inout
	   .mem_clk_n  ( mem_clk_n ),  // inout
	   .mem_dq     ( mem_dq    ),  // inout
	   .mem_dqs    ( mem_dqs   ),  // inout
	   
	   .led        (ddr_led    ),  // output         
	   .LED1       (ddr_LED1   )   // output      
	);


ddr2_dimm ddr2_dimm (     // ddr2 actual DIMM
	   
	   .mem_odt    ( mem_odt   ),  // output
	   .mem_cs_n   ( mem_cs_n  ),  // output
	   .mem_cke    ( mem_cke   ),  // output
	   .mem_addr   ( mem_addr  ),  // output
	   .mem_ba     ( mem_ba    ),  // output
	   .mem_ras_n  ( mem_ras_n ),  // output
	   .mem_cas_n  ( mem_cas_n ),  // output
	   .mem_we_n   ( mem_we_n  ),  // output
	   .mem_dm     ( mem_dm    ),  // output
                               
	   .mem_clk    ( mem_clk   ),  // inout
	   .mem_clk_n  ( mem_clk_n ),  // inout
	   .mem_dq     ( mem_dq    ),  // inout
	   .mem_dqs    ( mem_dqs   )   // inout	         
	);


initial begin
    sys_clk = 1'b0;
    forever #(SYS_CLK_PERIOD_PS/2) sys_clk = ~sys_clk;
end

initial begin
    sys_rst_n = 1'b1;
    #(SYS_CLK_PERIOD_PS*10) sys_rst_n = 1'b0;
    #(SYS_CLK_PERIOD_PS*10) sys_rst_n = 1'b1;    
end



endmodule


