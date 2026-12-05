// Measurement wrapper only: dot_product_engine with the SoC parameters (tr_soc_top_int: M = 4, N = 8), no added logic.
module dot_m4n8 (
    input  logic clk,
    input  logic rst_n,
    input  logic in_valid,
    output logic in_ready,
    input  logic [1:0]         op_mode,
    input  logic [7:0]         a_mat [4][8],
    input  logic [7:0]         b_vec [8],
    input  logic signed [31:0] c_vec [4],
    input  logic clear_acc,
    output logic out_valid,
    input  logic out_ready,
    output logic signed [31:0] out_vec [4]
);
    dot_product_engine #(.M(4), .N(8), .W(8), .ACC_W(32)) u_dot (.*);
endmodule
