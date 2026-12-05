#!/usr/bin/env python3
"""Multi-tile pilots (16 consecutive tiles of real golden data) of tr_nonlinear_vpu and the dedicated tr_* modules, for RTL and netlist simulation."""
import os, re
import numpy as np
G = os.path.dirname(os.path.abspath(__file__))
PNX = "/project/generic/users/yonatap/ws/ddp23_pulpenix/ddp23_pnx"
EXP = "/project/test_project/users/yonatap/ws/TR-PTQ_runs/gated_io10/export"
T = 16
d = np.load(PNX + "/tools/data/llama32_1b/golden/golden_vectors.npz", allow_pickle=True)
def hexf(name, a):
    with open(f"{G}/{name}.hex", "w") as f:
        for v in np.asarray(a).reshape(-1): f.write("%02x\n" % (int(v) & 255))
hexf("rms", d["rms_xcode_0"][:T * 8]); hexf("gate", d["sw_gate_L8"][0][:T * 8]); hexf("up", d["sw_up_L8"][0][:T * 8]); hexf("sm", d["sm_tiles"][:T])

def netlist_conns(mod):
    txt = open(f"{EXP}/{mod}/post_synth/{mod}.v").read()
    m = re.search(r"^module %s\((.*?)\);" % mod, txt, re.M | re.S)
    out = []
    for p in m.group(1).split(","):
        p = p.strip()
        a = re.match(r"\\(\w+)\[(\d+)\]$", p)
        out.append(".\\%s[%s] (%s[%s])" % (a[1], a[2], a[1], a[2]) if a else ".%s(%s)" % (p, p))
    return ",\n        ".join(out)

HEAD = """`timescale 1ns/1ps
module tb();
    localparam int N = 8, T = %d;
    logic clk = 0, rst_n = 0;
    always #1.65 clk = ~clk;
    initial begin #200000; $display("WATCHDOG"); $finish; end
    int unsigned cycles;
    int fo;
    // time discipline: stimulus changes 0.33 ns after the edge (the 10%% input delay of the synthesis), outputs are sampled 0.1 ns before the next edge
    task automatic next(); @(posedge clk); #0.33; cycles++; endtask
    task automatic to_sample(); #2.87; endtask
""" % T
START = """        repeat (3) @(posedge clk); #0.33; rst_n = 1; repeat (3) next();
        fo = $fopen({`OUTDIR, "/out.txt"}, "w");
        $dumpfile({`OUTDIR, "/activity.vcd"}); $dumpvars(0, tb.dut); cycles = 0;
        $display("DUMPSTART %0t", $time);
"""
END = """        next(); next();
        $display("DUMPEND %0t", $time);
        $dumpoff; $display("CYCLES %0d tiles %0d", cycles, T); $fclose(fo); $finish;
"""
def sdf(mod):
    return f"""`ifdef GATE
    initial $sdf_annotate("{EXP}/{mod}/post_synth/{mod}.sdf", dut);
`endif
"""

# ---------------------------------------------------------------- dedicated modules
def ded(mod, decl, body, params=""):
    return HEAD + decl + f"""
`ifdef GATE
    {mod} dut (
        {netlist_conns(mod)});
`else
    {mod} dut (.*);
`endif
""" + sdf(mod) + body + "endmodule\n"

ded_rms = ded("tr_rmsnorm", """    logic in_valid = 0; logic [1:0] cmd = 0; logic [3:0] log2n = 4'd7;
    logic signed [7:0] x_in [N]; logic out_valid; logic signed [11:0] y_out [N]; logic [15:0] scale_o;
    logic [7:0] mem [0:T*N-1];
""", """    task automatic run(input logic [1:0] c, input int t);
        cmd = c; for (int i = 0; i < N; i++) x_in[i] = mem[t*N+i]; in_valid = 1; next(); in_valid = 0;
        forever begin to_sample(); if (out_valid) break; next(); end
        if (c == 2'd3) begin $fwrite(fo, "y"); for (int i = 0; i < N; i++) $fwrite(fo, " %0d", $signed(y_out[i])); $fwrite(fo, "\\n"); end
        next();
    endtask
    initial begin
        $readmemh({`DATADIR, "/rms.hex"}, mem); for (int i = 0; i < N; i++) x_in[i] = '0;
""" + START + """        for (int t = 0; t < T; t++) run(t == 0 ? 2'd0 : 2'd1, t);
        run(2'd2, 0);
        for (int t = 0; t < T; t++) run(2'd3, t);
""" + END + "    end\n")

ded_sw = ded("tr_swiglu", """    logic in_valid = 0; logic [1:0] cmd = 0;
    logic signed [7:0] x_in [N]; logic out_valid; logic signed [11:0] y_out [N]; logic [15:0] scale_o;
    logic [7:0] g [0:T*N-1], u [0:T*N-1];
""", """    task automatic run(input logic [1:0] c, input bit is_up, input int t);
        cmd = c; for (int i = 0; i < N; i++) x_in[i] = is_up ? u[t*N+i] : g[t*N+i]; in_valid = 1; next(); in_valid = 0;
        forever begin to_sample(); if (out_valid) break; next(); end
        if (c == 2'd3) begin $fwrite(fo, "y"); for (int i = 0; i < N; i++) $fwrite(fo, " %0d", $signed(y_out[i])); $fwrite(fo, "\\n"); end
        if (c == 2'd2) $fwrite(fo, "e %0d\\n", $signed(scale_o));
        next();
    endtask
    initial begin
        $readmemh({`DATADIR, "/gate.hex"}, g); $readmemh({`DATADIR, "/up.hex"}, u); for (int i = 0; i < N; i++) x_in[i] = '0;
""" + START + """        for (int t = 0; t < T; t++) begin run(2'd0, 0, t); run(2'd1, 1, t); end
        run(2'd2, 1, 0);
        for (int t = 0; t < T; t++) begin run(2'd0, 0, t); run(2'd3, 1, t); end
""" + END + "    end\n")

ded_sm = ded("tr_softmax", """    logic in_valid = 0; logic signed [7:0] x_in [N]; logic out_valid; logic [7:0] p_out [N]; logic signed [7:0] z_o;
    logic [7:0] mem [0:T*N-1];
""", """    initial begin
        $readmemh({`DATADIR, "/sm.hex"}, mem); for (int i = 0; i < N; i++) x_in[i] = '0;
""" + START + """        for (int t = 0; t < T; t++) begin
            for (int i = 0; i < N; i++) x_in[i] = mem[t*N+i]; in_valid = 1; next(); in_valid = 0;
            forever begin to_sample(); if (out_valid) break; next(); end
            $fwrite(fo, "p"); for (int i = 0; i < N; i++) $fwrite(fo, " %0d", p_out[i]); $fwrite(fo, " z %0d\\n", $signed(z_o));
            next();
        end
""" + END + "    end\n")

# ---------------------------------------------------------------- shared VPU
VPU_DECL = """    localparam int W_VEC = 8, ACC_W = 32, LUT_IDX_W = 3;
    logic signed [7:0] sram_data_a [N], sram_data_b [N];
    logic signed [11:0] vpu_data_out [N];
    logic signed [7:0] ctrl_scalar_sub_val;
    logic signed [19:0] vpu_max_out;
    logic signed [31:0] vpu_dot_out;
    logic [11:0] vpu_inv_rms, inv_rms_in;
    logic [4:0] rms_log2n;
    logic signed [11:0] sw_silu_in [N];
    logic signed [5:0] sw_shift;
    logic signed [19:0] vpu_wide_out [N];
    logic [2:0] mux_bb_in_sel, mux_vecmul_b_sel, mux_vpu_out_sel, vecmul_scale_mode;
    logic [1:0] mux_mac_a_sel, mux_mac_b_sel, mux_vecmul_a_sel, mac_op_mode, vecmul_op_mode, bb_mode_post_ln;
    logic en_piped_max, mux_max_sel, en_mac_valid, en_vecmul_valid, mac_clear_acc, en_bb_valid, bb_bypass_ln, bb_shift_mode, bb_ln_pre_scaled;
    logic vpu_bb_valid_out, vpu_vecmul_valid_out, vpu_mac_valid_out, vpu_max_valid_out;
"""
PORTS = ["clk","rst_n","sram_data_a","sram_data_b","vpu_data_out","ctrl_scalar_sub_val","vpu_max_out","vpu_dot_out","vpu_inv_rms","rms_log2n","inv_rms_in",
         "sw_silu_in","sw_shift","vpu_wide_out","mux_bb_in_sel","mux_mac_a_sel","mux_mac_b_sel","mux_vecmul_a_sel","mux_vecmul_b_sel","mux_vpu_out_sel",
         "en_piped_max","mux_max_sel","en_mac_valid","en_vecmul_valid","mac_clear_acc","mac_op_mode","vecmul_op_mode","vecmul_scale_mode","en_bb_valid",
         "bb_bypass_ln","bb_shift_mode","bb_mode_post_ln","bb_ln_pre_scaled","vpu_bb_valid_out","vpu_vecmul_valid_out","vpu_mac_valid_out","vpu_max_valid_out"]
VPU_COMMON = """    // controller defaults (tr_soc_ctrl_int.sv "Safe Global Defaults")
    task automatic defaults();
        mux_bb_in_sel = 3'b011; mux_mac_a_sel = 0; mux_mac_b_sel = 0; mux_vecmul_a_sel = 0; mux_vecmul_b_sel = 0; mux_vpu_out_sel = 0;
        mac_clear_acc = 0; mac_op_mode = 0; vecmul_op_mode = 0; vecmul_scale_mode = 0; bb_shift_mode = 0; bb_bypass_ln = 0; bb_mode_post_ln = 0;
        bb_ln_pre_scaled = 0; mux_max_sel = 0; ctrl_scalar_sub_val = '0;
    endtask
    task automatic init_all();
        defaults(); en_piped_max = 0; en_mac_valid = 0; en_vecmul_valid = 0; en_bb_valid = 0; rms_log2n = 5'd7; inv_rms_in = '0; sw_shift = '0;
        for (int i = 0; i < N; i++) begin sram_data_a[i] = '0; sram_data_b[i] = '0; sw_silu_in[i] = '0; end
    endtask
    // one engine pass: pulse the enable for one cycle and wait for the engine's valid flag; the registered result is valid in that
    // cycle (valid_out is one register after the engine), so the task returns at its sample point and results can be read before next().
    task automatic pass_(input int eng, input bit clr = 0);
        if (eng == 0) en_piped_max = 1; else if (eng == 1) begin en_mac_valid = 1; mac_clear_acc = clr; end else if (eng == 2) en_bb_valid = 1; else en_vecmul_valid = 1;
        next(); en_piped_max = 0; en_mac_valid = 0; mac_clear_acc = 0; en_bb_valid = 0; en_vecmul_valid = 0;
        forever begin
            to_sample();
            if ((eng == 0 && vpu_max_valid_out) || (eng == 1 && vpu_mac_valid_out) || (eng == 2 && vpu_bb_valid_out) || (eng == 3 && vpu_vecmul_valid_out)) break;
            next();
        end
    endtask
"""
def vpu(decl, body):
    return HEAD + VPU_DECL + decl + f"""
`ifdef GATE
    tr_nonlinear_vpu dut (
        {netlist_conns("tr_nonlinear_vpu")});
`else
    tr_nonlinear_vpu dut ({", ".join(f".{p}({p})" for p in PORTS)});
`endif
""" + sdf("tr_nonlinear_vpu") + VPU_COMMON + body + "endmodule\n"

vpu_rms = vpu("""    logic [7:0] mem [0:T*N-1]; logic [11:0] inv_r;
""", """    initial begin
        $readmemh({`DATADIR, "/rms.hex"}, mem); init_all();
""" + START + """        for (int t = 0; t < T; t++) begin                     // RM_P1: sum of squares over the row
            defaults(); mux_mac_b_sel = 2'b10; for (int i = 0; i < N; i++) sram_data_a[i] = mem[t*N+i];
            pass_(1, t == 0); next();
        end
        defaults(); bb_shift_mode = 1; bb_ln_pre_scaled = 1; mux_bb_in_sel = 3'b000;      // RM_P2: mean -> ln lane -> rsq
        pass_(2); inv_r = vpu_inv_rms; next();
        for (int t = 0; t < T; t++) begin                     // RM_P4: apply
            defaults(); inv_rms_in = inv_r; for (int i = 0; i < N; i++) sram_data_a[i] = mem[t*N+i];
            vecmul_op_mode = 2'd1; vecmul_scale_mode = 3'b101; mux_vecmul_b_sel = 3'b011;
            pass_(3); $fwrite(fo, "y"); for (int i = 0; i < N; i++) $fwrite(fo, " %0d", $signed(vpu_data_out[i])); $fwrite(fo, "\\n"); next();
        end
""" + END + "    end\n")

vpu_sw = vpu("""    logic [7:0] g [0:T*N-1], u [0:T*N-1]; logic signed [11:0] silu_s [N]; logic [19:0] reg_max; logic signed [4:0] reg_e;
    function automatic logic signed [11:0] silu_round(input logic signed [19:0] w);
        logic signed [20:0] r; r = ($signed({w[19], w}) + 21'sd2) >>> 2;
        if (r > 2047) silu_round = 12'sd2047; else if (r < -2048) silu_round = -12'sd2048; else silu_round = 12'(r);
    endfunction
    function automatic logic signed [4:0] sw_gain_fn(input logic [19:0] maxp);
        logic [47:0] mx, lim; logic signed [4:0] e;
        mx = {maxp, 2'b00}; if (mx == 0) mx = 1; e = -5'sd8;
        for (int k = -8; k <= 10; k++) begin
            lim = 48'd2096128;
            if (k >= 0) begin if ((mx << k) <= lim) e = 5'(k); end else begin if (mx <= (lim << (-k))) e = 5'(k); end
        end
        sw_gain_fn = e;
    endfunction
    task automatic silu_group(input int t);                   // SW_P1: sigma ROM x gate
        defaults(); for (int i = 0; i < N; i++) sram_data_a[i] = g[t*N+i];
        vecmul_op_mode = 2'd1; mux_vecmul_b_sel = 3'b100; pass_(3);
        for (int i = 0; i < N; i++) silu_s[i] = silu_round(vpu_wide_out[i]); next();
    endtask
    task automatic product(input int t, input logic [2:0] mode);
        defaults(); for (int i = 0; i < N; i++) begin sram_data_a[i] = u[t*N+i]; sw_silu_in[i] = silu_s[i]; end
        vecmul_op_mode = 2'd0; vecmul_scale_mode = mode; mux_vecmul_b_sel = 3'b101; pass_(3);
    endtask
""", """    initial begin
        $readmemh({`DATADIR, "/gate.hex"}, g); $readmemh({`DATADIR, "/up.hex"}, u); init_all(); reg_max = 0;
""" + START + """        for (int t = 0; t < T; t++) begin
            silu_group(t); product(t, 3'b000); next();
            defaults(); mux_max_sel = 1; pass_(0); if (vpu_max_out > reg_max) reg_max = vpu_max_out; next();
        end
        reg_e = sw_gain_fn(reg_max); $fwrite(fo, "e %0d\\n", reg_e);
        for (int t = 0; t < T; t++) begin
            silu_group(t); sw_shift = 6'sd10 - 6'(reg_e); product(t, 3'b110);
            $fwrite(fo, "y"); for (int i = 0; i < N; i++) $fwrite(fo, " %0d", $signed(vpu_data_out[i])); $fwrite(fo, "\\n"); next();
        end
""" + END + "    end\n")

vpu_sm = vpu("""    logic [7:0] mem [0:T*N-1]; logic signed [7:0] r_max, r_log, r_z; logic signed [8:0] wide;
""", """    initial begin
        $readmemh({`DATADIR, "/sm.hex"}, mem); init_all();
""" + START + """        for (int t = 0; t < T; t++) begin
            defaults(); for (int i = 0; i < N; i++) sram_data_a[i] = mem[t*N+i];
            pass_(0); r_max = vpu_max_out[7:0]; next();                                                   // SM_P1
            defaults(); bb_bypass_ln = 1; ctrl_scalar_sub_val = r_max; mux_bb_in_sel = 3'b010; mac_op_mode = 2'd2; mux_mac_a_sel = 2'b01; mux_mac_b_sel = 2'b01;
            pass_(2); next(); pass_(1, 1); next();                                                        // SM_P2
            defaults(); mux_bb_in_sel = 3'b000; mux_vpu_out_sel = 3'b001; pass_(2); r_log = vpu_data_out[0][7:0]; next();     // SM_P3
            wide = $signed({r_max[7], r_max}) + $signed({r_log[7], r_log});
            r_z = (wide > 127) ? 8'sd127 : (wide < -128) ? -8'sd128 : wide[7:0];
            defaults(); ctrl_scalar_sub_val = r_z; bb_bypass_ln = 1; mux_bb_in_sel = 3'b010; vecmul_op_mode = 2'd2; vecmul_scale_mode = 3'b011;
            mux_vecmul_a_sel = 2'b11; mux_vecmul_b_sel = 3'b010;
            pass_(2); next(); pass_(3);                                                                   // SM_P4
            $fwrite(fo, "p"); for (int i = 0; i < N; i++) $fwrite(fo, " %0d", vpu_data_out[i][7:0]); $fwrite(fo, " z %0d\\n", r_z); next();
        end
""" + END + "    end\n")

for n, s in [("tr_rmsnorm", ded_rms), ("tr_swiglu", ded_sw), ("tr_softmax", ded_sm), ("vpu_rmsnorm", vpu_rms), ("vpu_swiglu", vpu_sw), ("vpu_softmax", vpu_sm)]:
    open(f"{G}/tb_{n}.sv", "w").write(s)
print("ok")
