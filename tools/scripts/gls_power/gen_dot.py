#!/usr/bin/env python3
"""Pilot of dot_product_engine (M = 4, N = 8, as in tr_soc_top_int): two row tiles of a streaming matmul over 256 contraction tiles (2048 columns),
real Llama-3.2-1B layer-8 gate_proj weights and pre-MLP norm output. GAP = idle cycles between beats (0: back to back; 3: one beat per 4 cycles,
the rate of the SoC sequencer, docs/llama/cycle-counts.md)."""
import re
G = "/project/test_project/users/yonatap/ws/TR-PTQ_runs/gls"
E = "/project/test_project/users/yonatap/ws/TR-PTQ_runs/udot/export/dot_m4n8/post_synth"
txt = open(E + "/dot_m4n8.v").read()
ports = re.search(r"^module dot_m4n8\((.*?)\);", txt, re.M | re.S).group(1)
conns = []
for p in ports.split(","):
    p = p.strip()
    a = re.match(r"\\(\w+)((?:\[\d+\])+)$", p)
    conns.append(".\\%s%s (%s%s)" % (a[1], a[2], a[1], a[2]) if a else ".%s(%s)" % (p, p))
tb = """`timescale 1ns/1ps
module tb();
    logic clk = 0, rst_n = 0;
    always #1.65 clk = ~clk;
    initial begin #200000; $display("WATCHDOG"); $finish; end
    logic in_valid = 0, in_ready, clear_acc = 0, out_valid, out_ready = 1;
    logic [1:0] op_mode = 0;
    logic [7:0] a_mat [4][8]; logic [7:0] b_vec [8];
    logic signed [31:0] c_vec [4], out_vec [4];
    logic [7:0] am [0:2*256*32-1], bm [0:2047];
    int unsigned cycles, nout; int fo;
    task automatic next(); @(posedge clk); #0.33; cycles++; endtask
    task automatic watch(); #2.87; if (out_valid) nout++; endtask      // sample 0.1 ns before the next edge
`ifdef GATE
    dot_m4n8 dut (
        """ + ",\n        ".join(conns) + """);
    initial $sdf_annotate(\"""" + E + """/dot_m4n8.sdf", dut);
`else
    dot_m4n8 dut (.*);
`endif
    initial begin
        $readmemh({`DATADIR, "/dot_a.hex"}, am); $readmemh({`DATADIR, "/dot_b.hex"}, bm);
        for (int m = 0; m < 4; m++) begin c_vec[m] = '0; for (int i = 0; i < 8; i++) a_mat[m][i] = '0; end
        for (int i = 0; i < 8; i++) b_vec[i] = '0;
        repeat (3) @(posedge clk); #0.33; rst_n = 1; repeat (3) next();
        fo = $fopen({`OUTDIR, "/out.txt"}, "w");
        $dumpfile({`OUTDIR, "/activity.vcd"}); $dumpvars(0, tb.dut); cycles = 0;
        for (int rt = 0; rt < 2; rt++) begin
            nout = 0;
            for (int ct = 0; ct < 256; ct++) begin
                for (int m = 0; m < 4; m++) for (int i = 0; i < 8; i++) a_mat[m][i] = am[(rt*256+ct)*32 + m*8 + i];
                for (int i = 0; i < 8; i++) b_vec[i] = bm[ct*8 + i];
                in_valid = 1; clear_acc = (ct == 0); watch(); next(); in_valid = 0; clear_acc = 0;
                for (int g = 0; g < `GAP; g++) begin watch(); next(); end
            end
            while (nout < 256) begin watch(); if (nout < 256) next(); end
            $fwrite(fo, "y %0d %0d %0d %0d\\n", out_vec[0], out_vec[1], out_vec[2], out_vec[3]); next();
        end
        $dumpoff; $display("CYCLES %0d beats 512", cycles); $fclose(fo); $finish;
    end
endmodule
"""
open(G + "/tb_dot.sv", "w").write(tb)
print("ok", len(conns), "ports")
