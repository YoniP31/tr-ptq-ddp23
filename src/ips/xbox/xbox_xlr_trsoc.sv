`timescale 1ns/1ps

// XBOX accelerator wrapper for tr_soc_top_int (XLR2)
//
// Exposes the full tr_soc_top_int pipeline (linear dot-product → requantize →
// nonlinear VPU) through the standard XBOX SRAM + host_regs interface.
//
// Memory layout (MEM0/MEM1 lines 4-6 / 4-5 — no overlap with XLR1):
//
//   MEM0 line 4  : a_mat[4][8]   — 4×8 INT8 matrix tile, row-major, little-endian
//                    word 0: a[0][0..3]  word 1: a[0][4..7]
//                    word 2: a[1][0..3]  word 3: a[1][4..7]
//                    word 4: a[2][0..3]  word 5: a[2][4..7]
//                    word 6: a[3][0..3]  word 7: a[3][4..7]
//   MEM0 line 5  : b_vec[8]    (words 0-1, bytes, signed INT8)
//                  c_vec[4×32b] (words 2-5, INT32 bias/accumulator)
//   MEM0 line 6  : ext_sram_b[8] (words 0-1, bytes, signed INT8)
//
//   MEM1 line 4  : vpu_data_out[8] — result written by HW. Softmax / SwiGLU-less commands: 8 bytes (words 0-1), softmax adds z at word 2.
//                  RMSNorm apply (0x0A) and SwiGLU apply (0x0C) produce 12-bit signed codes: sign-extended 16-bit halfwords,
//                  lane 2i in the low half of word i, lane 2i+1 in the high half (words 0-3); the SwiGLU row gain (0x0B) stays at word 2 of its own call.
//   MEM1 line 5  : word 0 write → triggers linear engine (dot_in_valid)
//                  word 7 read  → done flag (non-zero = done)
//
// host_regs control (write via APB before triggering):
//   host_regs[0]  CMD       0x01=Softmax (also writes the tile's z = max+ln(S) to MEM1 line 4 word 2)
//                           SwiGLU (two-pass, host-sequenced): 0x05=silu group, 0x06=max-tracking group,
//                           0x0B=row gain, 0x0C=apply group
//                           RMSNorm (tiled, host-sequenced): 0x07=sum-of-squares first tile, 0x08=next tile,
//                           0x09=scale (once per row), 0x0A=apply (per tile)
//   host_regs[1]  STATUS    read-back from tr_soc_ctrl_int (bit0=busy, bit1=done)
//   host_regs[2]  REQ_MULT  INT32 requantizer multiplier
//   host_regs[3]  REQ_SHIFT 6-bit requantizer right-shift
//   host_regs[6]  RMS_LOG2N log2(RMSNorm row length), forwarded to the controller by CMD 0x09
//
// Trigger address: XBOX_TCM_ADDR(1, 5, 0) = MEM1 line 5 word 0
//                = 1×1024×32 + 5×32 + 0 = 32928 = 19'h080A0
//
// Flow (CMD=1/2/0x0A, the usual single-tile path):
//   1. CPU writes a_mat, b_vec, c_vec, ext_sram_b to MEM0 lines 4-6
//   2. CPU writes REQ_MULT, REQ_SHIFT, CMD to host_regs[2,3,0]
//   3. CPU writes any value to XBOX_TCM_ADDR(1,5,0)  ← trigger
//   4. HW: reads inputs → writes MMIO → kicks dot_in_valid →
//          waits pipeline → writes VPU CMD → waits vpu_out_valid
//   5. HW writes result to MEM1 line 4, done flag to MEM1 line 5 word 7
//   6. CPU polls XBOX_TCM_ADDR(1,5,7) until non-zero, then reads MEM1 line 4
//
// SwiGLU (rows of n = 8*groups elements; see tr_soc_ctrl_int.sv) is sequenced by the host in two passes:
//   pass 1, per 8-lane group: stage gate x, CMD=0x05, trigger, poll;  stage up u, CMD=0x06, trigger, poll
//   once per row:             CMD=0x0B, trigger, poll; the row gain e (signed) is written to MEM1 line 4 word 2
//   pass 2, per group:        stage x, CMD=0x05;  stage u, CMD=0x0C, trigger, poll, read MEM1 line 4 (int8 result)
// "Stage" = the SAME a_mat/c_vec/ext_sram_b convention as CMD=1/2: a_mat=0, c_vec[0..3]=v[0..3], ext_sram_b[4..7]=v[4..7].
// CMDs 0x05 and 0x06 leave their result inside the controller (scratch_a / running max), so HW polls STATUS and
// skips the result write; 0x0C ends with write_ext_sram like CMD=1/2.
//
// RMSNorm (row of N = 8*tiles elements, N a power of two) is sequenced by the host:
//   write RMS_LOG2N -> per tile: stage x (same convention as CMD=5), CMD=0x07 (first) / 0x08 (rest),
//   trigger, poll done -> CMD=0x09, trigger, poll done (no staging; HW first forwards RMS_LOG2N to the
//   controller) -> per tile: stage x, CMD=0x0A, trigger, poll done, read MEM1 line 4.
// 0x07/0x08/0x09 produce no external result (they update the MAC accumulator / inv_rms register inside
// tr_soc_ctrl_int), so like CMD=5 they poll STATUS and skip WRITE_OUT.

module xbox_xlr_trsoc #(
    parameter NUM_MEMS           = 2,
    parameter LOG2_LINES_PER_MEM = 8
)(
    input  clk,
    input  rst_n,

    output logic [NUM_MEMS-1:0][LOG2_LINES_PER_MEM-1:0] xlr_mem_addr,
    output logic [NUM_MEMS-1:0][7:0][31:0]               xlr_mem_wdata,
    output logic [NUM_MEMS-1:0]     [31:0]               xlr_mem_be,
    output logic [NUM_MEMS-1:0]                          xlr_mem_rd,
    output logic [NUM_MEMS-1:0]                          xlr_mem_wr,
    input  logic [NUM_MEMS-1:0][7:0][31:0]               xlr_mem_rdata,

    input  [31:0][31:0] host_regs,
    input        [31:0] host_regs_valid_pulse,
    output logic [31:0][31:0] host_regs_data_out,
    output logic       [31:0] host_regs_valid_out,

    input [18:0] trig_soc_xmem_wr_addr,
    input        trig_soc_xmem_wr
);

    // ─── Parameters ───────────────────────────────────────────────
    localparam int M     = 4;   // linear engine output lanes
    localparam int N     = 8;   // vector dimension
    localparam int W     = 8;   // data width (bits)
    localparam int OUT_W = 12;  // VPU result width: RMSNorm / SwiGLU codes are 12-bit signed
    localparam int ACC_W = 32;

    // Trigger: MEM1 line 5 word 0 → 1*1024*32 + 5*32 = 19'h080A0
    localparam [18:0] CMD_TRIG_ADDR = 19'h080A0;

    // SRAM line assignments
    localparam MEM0 = 0, MEM1 = 1;
    localparam LINE_AMAT   = 8'd4;
    localparam LINE_BX     = 8'd5;  // b_vec + c_vec
    localparam LINE_SRAMB  = 8'd6;  // ext_sram_b
    localparam LINE_RESULT = 8'd4;  // MEM1: vpu_data_out
    localparam LINE_STATUS = 8'd5;  // MEM1: done flag at word 7

    // Pipeline wait: cycles between DOT_KICK and VPU_CMD.
    // Covers dot_product_engine + requantize_engine latency for N=8, M=4.
    // TODO: replace with req_out_valid port once exposed in tr_soc_top_int.
    localparam DOT_WAIT_CYCLES = 5'd16;

    // ─── Cycle counter (RTL_SIM only) — declared early to avoid forward ref ─
`ifdef RTL_SIM
    logic [31:0] cycle_count;
`endif

    // ─── Memory access struct ─────────────────────────────────────
    typedef struct packed {
        logic [LOG2_LINES_PER_MEM-1:0] addr;
        logic [7:0][31:0]              wdata;
        logic [7:0][3:0]               be;
        logic                          rd;
        logic                          wr;
    } to_mem_t;

    typedef struct packed { logic [7:0][31:0] rdata; } from_mem_t;

    to_mem_t   [NUM_MEMS-1:0] to_mem;
    from_mem_t [NUM_MEMS-1:0] from_mem;
    assign from_mem = xlr_mem_rdata;

    // ─── Trigger detection ────────────────────────────────────────
    logic trig_detected;
    assign trig_detected = trig_soc_xmem_wr && (trig_soc_xmem_wr_addr == CMD_TRIG_ADDR);

    // ─── State machine ────────────────────────────────────────────
    typedef enum logic [4:0] {
        IDLE,
        READ_A,    A_ACCESS,    A_SAMPLE,
        READ_BX,   BX_ACCESS,   BX_SAMPLE,
        READ_SB,   SB_ACCESS,   SB_SAMPLE,
        INIT_MULT,
        INIT_SHIFT,
        DOT_KICK,
        DOT_WAIT,
        RMS_CFG,
        VPU_CMD,
        VPU_WAIT,
        WRITE_OUT,
        WRITE_DONE,
        // Streaming matmul (CMD=0x04)
        MM_CFG_ROWS, MM_CFG_CTILES, MM_CFG_MULT, MM_CFG_SHIFT,
        MM_KICK, MM_RUN, MM_DONE
    } state_t;

    state_t current_state, next_state;

    // ─── Latched host_regs (CMD, REQ_MULT, REQ_SHIFT, matmul dims) ─
    logic [7:0]  latched_cmd;
    logic [31:0] latched_req_mult;
    logic [5:0]  latched_req_shift;
    logic [15:0] latched_mm_rows;    // host_regs[4]: matmul output row-tiles
    logic [15:0] latched_mm_ctiles;  // host_regs[5]: matmul contraction tiles
    logic [4:0]  latched_rms_log2n;  // host_regs[6]: RMSNorm log2(row length)
    logic        latched_mm_raw;     // host_regs[7][0]: matmul returns raw int32 accumulators instead of requantized int8

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            latched_cmd       <= 8'h01; // default: softmax
            latched_req_mult  <= 32'd1;
            latched_req_shift <= 6'd0;
            latched_mm_rows   <= 16'd1;
            latched_mm_ctiles <= 16'd1;
            latched_rms_log2n <= 5'd0;
            latched_mm_raw    <= 1'b0;
        end else begin
            if (host_regs_valid_pulse[0]) latched_cmd       <= host_regs[0][7:0];
            if (host_regs_valid_pulse[2]) latched_req_mult  <= host_regs[2];
            if (host_regs_valid_pulse[3]) latched_req_shift <= host_regs[3][5:0];
            if (host_regs_valid_pulse[4]) latched_mm_rows   <= host_regs[4][15:0];
            if (host_regs_valid_pulse[5]) latched_mm_ctiles <= host_regs[5][15:0];
            if (host_regs_valid_pulse[6]) latched_rms_log2n <= host_regs[6][4:0];
            if (host_regs_valid_pulse[7]) latched_mm_raw    <= host_regs[7][0];
        end
    end

    // ─── Input data registers ─────────────────────────────────────
    logic [W-1:0]            a_mat_s  [M][N];
    logic [W-1:0]            b_vec_s  [N];
    logic signed [ACC_W-1:0] c_vec_s  [M];
    logic signed [W-1:0]     sram_b_s [N];
    logic signed [OUT_W-1:0] vpu_result [N];

    // ─── DOT_WAIT counter ─────────────────────────────────────────
    logic [4:0] dot_wait_cnt;

    // ─── tr_soc_top_int interface wires ──────────────────────────
    logic        dot_in_valid, dot_in_ready;
    logic [7:0]  mmio_addr;
    logic [31:0] mmio_wdata;
    logic        mmio_wen;
    logic [31:0] mmio_rdata;
    logic        vpu_out_valid;
    logic signed [OUT_W-1:0] vpu_data_out [N];

    // ─── Streaming matmul (CMD=0x04) adapter wires ───────────────
    // Dedicated SRAM regions (do not overlap the single-tile lines 4-6):
    localparam [7:0] MM_A_BASE   = 8'd16;  // MEM0: a-tiles, row_tile*num_ct + ctile
    localparam [7:0] MM_B_BASE   = 8'd16;  // MEM1: b-tiles, ctile
    localparam [7:0] MM_OUT_BASE = 8'd128; // MEM1: results, row_tile
    localparam [2:0] MM_RD_LAT   = 3'd2;   // SRAM read latency (addr -> rdata)

    logic [15:0]         mm_tile_row, mm_tile_col;
    logic                mm_mem_rd, mm_mem_valid;
    logic [W-1:0]        mm_a_tile [M][N];
    logic [W-1:0]        mm_b_tile [N];
    logic                mm_out_we;
    logic [15:0]         mm_out_row;
    logic signed [W-1:0] mm_out_data [M];
    logic signed [ACC_W-1:0] mm_out_acc [M];

    tr_soc_top_int #(.M(M), .N(N), .W(W), .OUT_W(OUT_W), .ACC_W(ACC_W)) u_trsoc (
        .clk          (clk),
        .rst_n        (rst_n),
        .mmio_addr    (mmio_addr),
        .mmio_wdata   (mmio_wdata),
        .mmio_wen     (mmio_wen),
        .mmio_rdata   (mmio_rdata),
        .dot_in_valid (dot_in_valid),
        .dot_in_ready (dot_in_ready),
        // Single-tile path initialises the accumulator with c_vec each fire; the
        // matmul path overrides clear_acc internally while mm_busy.
        .clear_acc    (1'b1),
        .a_mat        (a_mat_s),
        .b_vec        (b_vec_s),
        .c_vec        (c_vec_s),
        .ext_sram_b   (sram_b_s),
        .vpu_out_valid(vpu_out_valid),
        .vpu_data_out (vpu_data_out),
        // streaming matmul memory interface
        .mm_tile_row  (mm_tile_row),
        .mm_tile_col  (mm_tile_col),
        .mm_mem_rd    (mm_mem_rd),
        .mm_mem_valid (mm_mem_valid),
        .mm_a_tile    (mm_a_tile),
        .mm_b_tile    (mm_b_tile),
        .mm_out_we    (mm_out_we),
        .mm_out_row   (mm_out_row),
        .mm_out_data  (mm_out_data),
        .mm_out_acc   (mm_out_acc)
    );

    // ─── Matmul read-service FSM ──────────────────────────────────
    // Services mm_mem_rd with the same SRAM read latency as the single-tile
    // path (issue -> ACCESS -> SAMPLE -> VALID).  A-tiles are addressed by a
    // linear index (row_tile*num_ctiles + ctile) maintained as a running
    // counter, so no multiplier is needed; B-tiles by ctile (re-read per row).
    typedef enum logic [1:0] {MM_RD_IDLE, MM_RD_ACCESS, MM_RD_SAMPLE, MM_RD_VALID} mm_rd_state_t;
    mm_rd_state_t mm_rd_state;
    logic [W-1:0] mm_a_tile_r [M][N];
    logic [W-1:0] mm_b_tile_r [N];
    logic [7:0]   mm_a_lin_idx;   // linear A-tile index (row_tile*num_ct + ctile)

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            mm_rd_state  <= MM_RD_IDLE;
            mm_a_lin_idx <= '0;
            for (int m = 0; m < M; m++) for (int i = 0; i < N; i++) mm_a_tile_r[m][i] <= '0;
            for (int i = 0; i < N; i++) mm_b_tile_r[i] <= '0;
        end else begin
            if (current_state == MM_KICK) mm_a_lin_idx <= '0;  // reset at matmul start

            if (current_state != MM_RUN) begin
                mm_rd_state <= MM_RD_IDLE;
            end else begin
                case (mm_rd_state)
                    MM_RD_IDLE:   if (mm_mem_rd) mm_rd_state <= MM_RD_ACCESS;
                    MM_RD_ACCESS: mm_rd_state <= MM_RD_SAMPLE;
                    MM_RD_SAMPLE: begin
                        for (int m = 0; m < M; m++)
                            for (int k = 0; k < N; k++)
                                mm_a_tile_r[m][k] <= from_mem[MEM0].rdata[m*2 + k/4][(k%4)*8 +: 8];
                        for (int i = 0; i < N; i++)
                            mm_b_tile_r[i] <= from_mem[MEM1].rdata[i/4][(i%4)*8 +: 8];
                        mm_rd_state <= MM_RD_VALID;
                    end
                    MM_RD_VALID: begin
                        mm_a_lin_idx <= mm_a_lin_idx + 8'd1;  // consumed -> next A tile
                        mm_rd_state  <= MM_RD_IDLE;
                    end
                endcase
            end
        end
    end

    assign mm_mem_valid = (mm_rd_state == MM_RD_VALID);
    always_comb begin
        for (int m = 0; m < M; m++)
            for (int i = 0; i < N; i++) mm_a_tile[m][i] = mm_a_tile_r[m][i];
        for (int i = 0; i < N; i++) mm_b_tile[i] = mm_b_tile_r[i];
    end

    // ─── Combinational: next-state + memory + MMIO control ───────
    always_comb begin
        to_mem       = '0;
        next_state   = current_state;
        dot_in_valid = 1'b0;
        mmio_addr    = 8'h00;
        mmio_wdata   = 32'h00;
        mmio_wen     = 1'b0;

        case (current_state)

            IDLE: if (trig_detected)
                next_state = (latched_cmd == 8'h04) ? MM_CFG_ROWS :
                             (latched_cmd == 8'h09) ? RMS_CFG :     // RMSNorm scale: no staging, just log2N
                             (latched_cmd == 8'h0B) ? VPU_CMD :     // SwiGLU row gain: no staging
                                                        READ_A;

            // --- Read a_mat from MEM0 line 4 ---
            READ_A: begin
                to_mem[MEM0].addr = LINE_AMAT;
                to_mem[MEM0].rd   = 1;
                next_state = A_ACCESS;
            end
            A_ACCESS: next_state = A_SAMPLE;
            A_SAMPLE: next_state = READ_BX;

            // --- Read b_vec + c_vec from MEM0 line 5 ---
            READ_BX: begin
                to_mem[MEM0].addr = LINE_BX;
                to_mem[MEM0].rd   = 1;
                next_state = BX_ACCESS;
            end
            BX_ACCESS: next_state = BX_SAMPLE;
            BX_SAMPLE: next_state = READ_SB;

            // --- Read ext_sram_b from MEM0 line 6 ---
            READ_SB: begin
                to_mem[MEM0].addr = LINE_SRAMB;
                to_mem[MEM0].rd   = 1;
                next_state = SB_ACCESS;
            end
            SB_ACCESS: next_state = SB_SAMPLE;
            SB_SAMPLE: next_state = INIT_MULT;

            // --- Write REQ_MULT to MMIO ---
            INIT_MULT: begin
                mmio_wen   = 1;
                mmio_addr  = 8'h08;
                mmio_wdata = latched_req_mult;
                next_state = INIT_SHIFT;
            end

            // --- Write REQ_SHIFT to MMIO ---
            INIT_SHIFT: begin
                mmio_wen   = 1;
                mmio_addr  = 8'h0C;
                mmio_wdata = {26'b0, latched_req_shift};
                next_state = DOT_KICK;
            end

            // --- Assert dot_in_valid (one cycle when dot_in_ready) ---
            DOT_KICK: begin
                dot_in_valid = 1'b1;
                if (dot_in_ready) next_state = DOT_WAIT;
            end

            // --- Wait for linear + requantize pipeline to settle ---
            DOT_WAIT: begin
                if (dot_wait_cnt == DOT_WAIT_CYCLES - 1)
                    next_state = VPU_CMD;
            end

            // --- RMSNorm scale: forward log2(row length) to the controller, then fire the op ---
            RMS_CFG: begin
                mmio_wen   = 1;
                mmio_addr  = 8'h18;   // ADDR_RMS_LOG2N
                mmio_wdata = {27'b0, latched_rms_log2n};
                next_state = VPU_CMD;
            end

            // --- Write VPU CMD to MMIO (fires the nonlinear op) ---
            VPU_CMD: begin
                mmio_wen   = 1;
                mmio_addr  = 8'h00;
                mmio_wdata = {24'b0, latched_cmd};
                next_state = VPU_WAIT;
            end

            // --- Wait for completion ---
            // SwiGLU CMDs 5/6 (scratch_a / running max), RMSNorm CMDs 7/8/9 (MAC accumulator /
            // inv_rms register) and SwiGLU CMD 0xB (row gain) never assert write_ext_sram -- vpu_out_valid
            // would never pulse, hanging this state forever. Poll STATUS
            // (bit1=done) directly instead, and skip WRITE_OUT: there is no
            // externally-visible result to write back for this command.
            VPU_WAIT: begin
                if (latched_cmd == 8'h05 || latched_cmd == 8'h06 || latched_cmd == 8'h07 || latched_cmd == 8'h08 || latched_cmd == 8'h09) begin
                    mmio_addr = 8'h04;  // ADDR_STATUS
                    if (mmio_rdata[1]) next_state = WRITE_DONE;
                end else if (latched_cmd == 8'h0B) begin
                    mmio_addr = 8'h04;
                    if (mmio_rdata[1]) next_state = WRITE_OUT;   // report the row gain
                end else begin
                    if (vpu_out_valid) next_state = WRITE_OUT;
                end
            end

            // --- Write vpu_data_out to MEM1 line 4 ---
            WRITE_OUT: if (latched_cmd == 8'h0B) begin
                // SwiGLU row gain e (sign-extended) at word 2 of the result line
                mmio_addr             = 8'h1C;   // ADDR_SW_E
                to_mem[MEM1].addr     = LINE_RESULT;
                to_mem[MEM1].wr       = 1;
                to_mem[MEM1].wdata[2] = mmio_rdata;
                to_mem[MEM1].be[2]    = 4'hf;
                next_state = WRITE_DONE;
            end else begin
                to_mem[MEM1].addr     = LINE_RESULT;
                to_mem[MEM1].wr       = 1;
                if (latched_cmd == 8'h0A || latched_cmd == 8'h0C) begin
                    // 12-bit codes (RMSNorm apply, SwiGLU apply): sign-extended 16-bit halfwords, lane 2i low, lane 2i+1 high
                    for (int w = 0; w < 4; w++) begin
                        to_mem[MEM1].wdata[w] = {{(16-OUT_W){vpu_result[2*w+1][OUT_W-1]}}, vpu_result[2*w+1],
                                                 {(16-OUT_W){vpu_result[2*w  ][OUT_W-1]}}, vpu_result[2*w  ]};
                        to_mem[MEM1].be[w]    = 4'hf;
                    end
                end else begin
                    to_mem[MEM1].wdata[0] = {vpu_result[3][W-1:0], vpu_result[2][W-1:0],
                                              vpu_result[1][W-1:0], vpu_result[0][W-1:0]};
                    to_mem[MEM1].wdata[1] = {vpu_result[7][W-1:0], vpu_result[6][W-1:0],
                                              vpu_result[5][W-1:0], vpu_result[4][W-1:0]};
                    to_mem[MEM1].be[0]    = 4'hf;
                    to_mem[MEM1].be[1]    = 4'hf;
                end
                if (latched_cmd == 8'h01) begin
                    // Softmax: also report the tile's z = sat8(max + ln(S)) at word 2 (CPU combines tiles with it)
                    mmio_addr             = 8'h20;   // ADDR_SM_Z
                    to_mem[MEM1].wdata[2] = mmio_rdata;
                    to_mem[MEM1].be[2]    = 4'hf;
                end
                next_state = WRITE_DONE;
            end

            // --- Write done flag to MEM1 line 5 word 7 ---
            WRITE_DONE: begin
                to_mem[MEM1].addr     = LINE_STATUS;
                to_mem[MEM1].wr       = 1;
`ifdef RTL_SIM
                to_mem[MEM1].wdata[1] = cycle_count;
                to_mem[MEM1].be[1]    = 4'hf;
`endif
                to_mem[MEM1].wdata[7] = 32'd1;
                to_mem[MEM1].be[7]    = 4'hf;
                next_state = IDLE;
            end

            // ===== Streaming matmul (CMD=0x04) =====
            // Forward dims + requant params into tr_soc_top_int, then kick.
            MM_CFG_ROWS: begin
                mmio_wen = 1; mmio_addr = 8'h10; mmio_wdata = {16'b0, latched_mm_rows};
                next_state = MM_CFG_CTILES;
            end
            MM_CFG_CTILES: begin
                mmio_wen = 1; mmio_addr = 8'h14; mmio_wdata = {16'b0, latched_mm_ctiles};
                next_state = MM_CFG_MULT;
            end
            MM_CFG_MULT: begin
                mmio_wen = 1; mmio_addr = 8'h08; mmio_wdata = latched_req_mult;
                next_state = MM_CFG_SHIFT;
            end
            MM_CFG_SHIFT: begin
                mmio_wen = 1; mmio_addr = 8'h0C; mmio_wdata = {26'b0, latched_req_shift};
                next_state = MM_KICK;
            end
            MM_KICK: begin
                mmio_wen = 1; mmio_addr = 8'h00; mmio_wdata = {24'b0, 8'h04};
                next_state = MM_RUN;
            end

            // Service SRAM reads for the sequencer, capture results, poll STATUS.
            MM_RUN: begin
                mmio_addr = 8'h04;  // poll STATUS (read-only)

                // A-tile (MEM0) + B-tile (MEM1) read on a sequencer request.
                if (mm_rd_state == MM_RD_IDLE && mm_mem_rd) begin
                    to_mem[MEM0].addr = MM_A_BASE + mm_a_lin_idx;
                    to_mem[MEM0].rd   = 1'b1;
                    to_mem[MEM1].addr = MM_B_BASE + mm_tile_col[7:0];
                    to_mem[MEM1].rd   = 1'b1;
                end

                // Result-tile write (M mantissas) on a sequencer capture.  This
                // only fires when feeding is done, so it never collides with a
                // B-read on MEM1.
                if (mm_out_we) begin
                    to_mem[MEM1].wr       = 1'b1;
                    if (latched_mm_raw) begin
                        // raw mode: four int32 accumulators per row-tile, two row-tiles per line
                        to_mem[MEM1].addr = MM_OUT_BASE + {1'b0, mm_out_row[7:1]};
                        for (int m = 0; m < M; m++) begin
                            to_mem[MEM1].wdata[(mm_out_row[0] ? 4 : 0) + m] = mm_out_acc[m];
                            to_mem[MEM1].be   [(mm_out_row[0] ? 4 : 0) + m] = 4'hf;
                        end
                    end else begin
                        to_mem[MEM1].addr     = MM_OUT_BASE + mm_out_row[7:0];
                        to_mem[MEM1].wdata[0] = {mm_out_data[3], mm_out_data[2],
                                                  mm_out_data[1], mm_out_data[0]};
                        to_mem[MEM1].be[0]    = 4'hf;
                    end
                end

                if (mmio_rdata[1]) next_state = MM_DONE;  // tr_soc_top_int done
            end

            MM_DONE: begin
                to_mem[MEM1].addr     = LINE_STATUS;
                to_mem[MEM1].wr       = 1'b1;
                to_mem[MEM1].wdata[7] = 32'd1;
                to_mem[MEM1].be[7]    = 4'hf;
                next_state = IDLE;
            end

            default: next_state = IDLE;
        endcase
    end

    // ─── Sequential: state + counter ─────────────────────────────
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            current_state <= IDLE;
            dot_wait_cnt  <= '0;
        end else begin
            current_state <= next_state;
            if (current_state == DOT_WAIT)
                dot_wait_cnt <= dot_wait_cnt + 1;
            else
                dot_wait_cnt <= '0;
        end
    end

    // ─── Sequential: data capture ─────────────────────────────────
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            for (int i = 0; i < M; i++)
                for (int j = 0; j < N; j++) a_mat_s[i][j] <= '0;
            for (int j = 0; j < N; j++) b_vec_s[j]  <= '0;
            for (int i = 0; i < M; i++) c_vec_s[i]  <= '0;
            for (int j = 0; j < N; j++) sram_b_s[j] <= '0;
            for (int j = 0; j < N; j++) vpu_result[j] <= '0;
        end else begin
            // a_mat: MEM0 line 4, 2 bytes per word (row-major, little-endian)
            if (current_state == A_SAMPLE) begin
                a_mat_s[0][0] <= from_mem[MEM0].rdata[0][ 7: 0];
                a_mat_s[0][1] <= from_mem[MEM0].rdata[0][15: 8];
                a_mat_s[0][2] <= from_mem[MEM0].rdata[0][23:16];
                a_mat_s[0][3] <= from_mem[MEM0].rdata[0][31:24];
                a_mat_s[0][4] <= from_mem[MEM0].rdata[1][ 7: 0];
                a_mat_s[0][5] <= from_mem[MEM0].rdata[1][15: 8];
                a_mat_s[0][6] <= from_mem[MEM0].rdata[1][23:16];
                a_mat_s[0][7] <= from_mem[MEM0].rdata[1][31:24];
                a_mat_s[1][0] <= from_mem[MEM0].rdata[2][ 7: 0];
                a_mat_s[1][1] <= from_mem[MEM0].rdata[2][15: 8];
                a_mat_s[1][2] <= from_mem[MEM0].rdata[2][23:16];
                a_mat_s[1][3] <= from_mem[MEM0].rdata[2][31:24];
                a_mat_s[1][4] <= from_mem[MEM0].rdata[3][ 7: 0];
                a_mat_s[1][5] <= from_mem[MEM0].rdata[3][15: 8];
                a_mat_s[1][6] <= from_mem[MEM0].rdata[3][23:16];
                a_mat_s[1][7] <= from_mem[MEM0].rdata[3][31:24];
                a_mat_s[2][0] <= from_mem[MEM0].rdata[4][ 7: 0];
                a_mat_s[2][1] <= from_mem[MEM0].rdata[4][15: 8];
                a_mat_s[2][2] <= from_mem[MEM0].rdata[4][23:16];
                a_mat_s[2][3] <= from_mem[MEM0].rdata[4][31:24];
                a_mat_s[2][4] <= from_mem[MEM0].rdata[5][ 7: 0];
                a_mat_s[2][5] <= from_mem[MEM0].rdata[5][15: 8];
                a_mat_s[2][6] <= from_mem[MEM0].rdata[5][23:16];
                a_mat_s[2][7] <= from_mem[MEM0].rdata[5][31:24];
                a_mat_s[3][0] <= from_mem[MEM0].rdata[6][ 7: 0];
                a_mat_s[3][1] <= from_mem[MEM0].rdata[6][15: 8];
                a_mat_s[3][2] <= from_mem[MEM0].rdata[6][23:16];
                a_mat_s[3][3] <= from_mem[MEM0].rdata[6][31:24];
                a_mat_s[3][4] <= from_mem[MEM0].rdata[7][ 7: 0];
                a_mat_s[3][5] <= from_mem[MEM0].rdata[7][15: 8];
                a_mat_s[3][6] <= from_mem[MEM0].rdata[7][23:16];
                a_mat_s[3][7] <= from_mem[MEM0].rdata[7][31:24];
            end

            // b_vec (bytes, words 0-1) + c_vec (INT32, words 2-5): MEM0 line 5
            if (current_state == BX_SAMPLE) begin
                b_vec_s[0] <= from_mem[MEM0].rdata[0][ 7: 0];
                b_vec_s[1] <= from_mem[MEM0].rdata[0][15: 8];
                b_vec_s[2] <= from_mem[MEM0].rdata[0][23:16];
                b_vec_s[3] <= from_mem[MEM0].rdata[0][31:24];
                b_vec_s[4] <= from_mem[MEM0].rdata[1][ 7: 0];
                b_vec_s[5] <= from_mem[MEM0].rdata[1][15: 8];
                b_vec_s[6] <= from_mem[MEM0].rdata[1][23:16];
                b_vec_s[7] <= from_mem[MEM0].rdata[1][31:24];
                c_vec_s[0] <= $signed(from_mem[MEM0].rdata[2]);
                c_vec_s[1] <= $signed(from_mem[MEM0].rdata[3]);
                c_vec_s[2] <= $signed(from_mem[MEM0].rdata[4]);
                c_vec_s[3] <= $signed(from_mem[MEM0].rdata[5]);
            end

            // ext_sram_b (bytes, words 0-1): MEM0 line 6
            if (current_state == SB_SAMPLE) begin
                sram_b_s[0] <= from_mem[MEM0].rdata[0][ 7: 0];
                sram_b_s[1] <= from_mem[MEM0].rdata[0][15: 8];
                sram_b_s[2] <= from_mem[MEM0].rdata[0][23:16];
                sram_b_s[3] <= from_mem[MEM0].rdata[0][31:24];
                sram_b_s[4] <= from_mem[MEM0].rdata[1][ 7: 0];
                sram_b_s[5] <= from_mem[MEM0].rdata[1][15: 8];
                sram_b_s[6] <= from_mem[MEM0].rdata[1][23:16];
                sram_b_s[7] <= from_mem[MEM0].rdata[1][31:24];
            end

            // Capture VPU output on valid pulse
            if (vpu_out_valid)
                for (int j = 0; j < N; j++) vpu_result[j] <= vpu_data_out[j];
        end
    end

    // ─── Sequential: registered memory output ports ───────────────
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            xlr_mem_addr  <= '0;
            xlr_mem_wdata <= '0;
            xlr_mem_be    <= '0;
            xlr_mem_rd    <= '0;
            xlr_mem_wr    <= '0;
        end else begin
            xlr_mem_addr [MEM1:MEM0] <= {to_mem[MEM1].addr,  to_mem[MEM0].addr  };
            xlr_mem_wdata[MEM1:MEM0] <= {to_mem[MEM1].wdata, to_mem[MEM0].wdata };
            xlr_mem_be   [MEM1:MEM0] <= {to_mem[MEM1].be,    to_mem[MEM0].be    };
            xlr_mem_rd   [MEM1:MEM0] <= {to_mem[MEM1].rd,    to_mem[MEM0].rd    };
            xlr_mem_wr   [MEM1:MEM0] <= {to_mem[MEM1].wr,    to_mem[MEM0].wr    };
        end
    end

    // ─── Cycle counter sequential logic ───────────────────────────
`ifdef RTL_SIM
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) cycle_count <= '0;
        else if (current_state == IDLE && next_state != IDLE) cycle_count <= 32'd1;
        else if (current_state != IDLE)                       cycle_count <= cycle_count + 32'd1;
    end
`endif

    // ─── host_regs: route mmio_rdata to STATUS read-back ─────────
    always_comb begin
        host_regs_data_out    = '0;
        host_regs_data_out[1] = mmio_rdata; // STATUS readable via APB reg 1
        host_regs_valid_out   = 32'd0;
        host_regs_valid_out[1] = 1'b1;      // STATUS always valid
    end

endmodule