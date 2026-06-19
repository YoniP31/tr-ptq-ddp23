`timescale 1ns/1ps

// XBOX accelerator wrapper for tr_swiglu (INT8 SwiGLU, N=8 lanes)
//
// Memory protocol (NUM_MEMS=2, LOG2_LINES_PER_MEM=8):
//   MEM0 line 0  : x_in[0..7]   — 8 signed bytes written by CPU
//   MEM0 line 1  : g_in[0..7]   — 8 signed bytes written by CPU
//   MEM1 line 0  : y_out[0..7]  — 8 signed bytes written by HW
//   MEM1 line 1  : cmd / status
//                    word 0 write → triggers accelerator
//                    word 7       → done flag (HW writes 1 when done)
//
// CPU trigger:  write any value to XBOX_TCM_ADDR(1, 1, 0)
// CPU poll:     read XBOX_TCM_ADDR(1, 1, 7) until non-zero
// CPU result:   read XBOX_TCM_ADDR(1, 0, 0) and XBOX_TCM_ADDR(1, 0, 1)

module xbox_xlr_swiglu #(
    parameter NUM_MEMS           = 2,
    parameter LOG2_LINES_PER_MEM = 8
)(
    input  clk,
    input  rst_n,

    // XBOX memories interface
    output logic [NUM_MEMS-1:0][LOG2_LINES_PER_MEM-1:0] xlr_mem_addr,
    output logic [NUM_MEMS-1:0][7:0][31:0]               xlr_mem_wdata,
    output logic [NUM_MEMS-1:0]     [31:0]               xlr_mem_be,
    output logic [NUM_MEMS-1:0]                          xlr_mem_rd,
    output logic [NUM_MEMS-1:0]                          xlr_mem_wr,
    input  logic [NUM_MEMS-1:0][7:0][31:0]               xlr_mem_rdata,

    // Command Status Register Interface (unused — kept for compatibility)
    input  [31:0][31:0] host_regs,
    input        [31:0] host_regs_valid_pulse,
    output logic [31:0][31:0] host_regs_data_out,
    output logic       [31:0] host_regs_valid_out,

    // Trigger: fired when CPU writes to XBOX TCM memory
    input [18:0] trig_soc_xmem_wr_addr,
    input        trig_soc_xmem_wr
);

    // ─── Constants ────────────────────────────────────────────────
    localparam int N     = 8;
    localparam int W     = 8;
    localparam int ACC_W = 32;

    // Trigger address = XBOX_TCM_OFFSET_ADDR(1, 1, 0)
    //   = 1*1024*32 + 1*32 + 0 = 32800 = 19'h08020
    localparam [18:0] CMD_TRIG_ADDR = 19'h08020;

    // Memory index aliases
    localparam MEM0 = 0, MEM1 = 1;

    // ─── Memory access struct (same pattern as xbox_xlr_aa) ───────
    typedef struct packed {
        logic [LOG2_LINES_PER_MEM-1:0] addr;
        logic [7:0][31:0]              wdata;
        logic [7:0][3:0]               be;    // per-word byte enables
        logic                          rd;
        logic                          wr;
    } to_mem_t;

    typedef struct packed { logic [7:0][31:0] rdata; } from_mem_t;

    to_mem_t   [NUM_MEMS-1:0] to_mem;
    from_mem_t [NUM_MEMS-1:0] from_mem;

    assign from_mem = xlr_mem_rdata;

    // ─── Trigger ──────────────────────────────────────────────────
    logic trig_detected;
    assign trig_detected = trig_soc_xmem_wr && (trig_soc_xmem_wr_addr == CMD_TRIG_ADDR);

    // ─── State machine ────────────────────────────────────────────
    typedef enum logic [4:0] {
        IDLE,
        READ_CMD,    CMD_ACCESS,  CMD_SAMPLE,
        READ_X,      X_ACCESS,    X_SAMPLE,
        READ_G,      G_ACCESS,    G_SAMPLE,
        PASS0_KICK,  PASS0_WAIT,
        PASS1_KICK,  PASS1_WAIT,
        PASS2_KICK,  PASS2_WAIT,
        PASS3_KICK,  PASS3_WAIT,
        WRITE_RESULT,
        WRITE_DONE
    } state_t;

    state_t current_state, next_state;

    // ─── Cycle counter (trigger → done) — simulation only ────────
`ifdef RTL_SIM
    logic [31:0] cycle_count;
`endif

    // ─── Data registers ───────────────────────────────────────────
    logic signed [W-1:0] x_saved   [N];
    logic signed [W-1:0] g_saved   [N];
    logic signed [W-1:0] pass0_out [N];  // E = exp(-alpha|x|)
    logic signed [W-1:0] pass1_out [N];  // sigma = 1/(1+E)
    logic signed [W-1:0] pass2_out [N];  // silu = x * sigma
    logic signed [W-1:0] y_result  [N];  // y = silu * g

    // ─── tr_swiglu wires ──────────────────────────────────────────
    logic              xlr_valid_in;
    logic [1:0]        xlr_mode;
    logic signed [W-1:0] xlr_x_in   [N];
    logic signed [W-1:0] xlr_aux_in [N];
    logic              xlr_valid_out;
    logic signed [W-1:0] xlr_y_out  [N];

    tr_swiglu #(.N(N), .W(W), .FRAC_W(4), .ACC_W(ACC_W)) u_swiglu (
        .clk       (clk),
        .rst_n     (rst_n),
        .valid_in  (xlr_valid_in),
        .mode      (xlr_mode),
        .x_in      (xlr_x_in),
        .aux_in    (xlr_aux_in),
        .valid_out (xlr_valid_out),
        .y_out     (xlr_y_out)
    );

    // ─── Combinational: next-state and memory/accelerator control ─
    always_comb begin
        to_mem       = '0;
        next_state   = current_state;
        xlr_valid_in = 1'b0;
        xlr_mode     = 2'b00;
        for (int j = 0; j < N; j++) begin
            xlr_x_in[j]   = '0;
            xlr_aux_in[j] = '0;
        end

        case (current_state)

            IDLE: if (trig_detected) next_state = READ_CMD;

            // --- Read command word (MEM1 line 1) ---
            READ_CMD: begin
                to_mem[MEM1].addr = 1;
                to_mem[MEM1].rd   = 1;
                next_state = CMD_ACCESS;
            end
            CMD_ACCESS: next_state = CMD_SAMPLE;
            CMD_SAMPLE: next_state = READ_X;  // could decode cmd here if needed

            // --- Read x inputs (MEM0 line 0) ---
            READ_X: begin
                to_mem[MEM0].addr = 0;
                to_mem[MEM0].rd   = 1;
                next_state = X_ACCESS;
            end
            X_ACCESS: next_state = X_SAMPLE;
            X_SAMPLE: next_state = READ_G;

            // --- Read g inputs (MEM0 line 1) ---
            READ_G: begin
                to_mem[MEM0].addr = 1;
                to_mem[MEM0].rd   = 1;
                next_state = G_ACCESS;
            end
            G_ACCESS: next_state = G_SAMPLE;
            G_SAMPLE: next_state = PASS0_KICK;

            // --- Pass 0: E = exp(-alpha|x|) ---
            PASS0_KICK: begin
                xlr_valid_in = 1'b1;
                xlr_mode     = 2'b00;
                for (int j = 0; j < N; j++) xlr_x_in[j] = x_saved[j];
                next_state = PASS0_WAIT;
            end
            PASS0_WAIT: begin
                xlr_mode = 2'b00;
                for (int j = 0; j < N; j++) xlr_x_in[j] = x_saved[j];
                if (xlr_valid_out) next_state = PASS1_KICK;
            end

            // --- Pass 1: sigma = 1/(1+E) ---
            PASS1_KICK: begin
                xlr_valid_in = 1'b1;
                xlr_mode     = 2'b01;
                for (int j = 0; j < N; j++) xlr_x_in[j] = pass0_out[j];
                next_state = PASS1_WAIT;
            end
            PASS1_WAIT: begin
                xlr_mode = 2'b01;
                for (int j = 0; j < N; j++) xlr_x_in[j] = pass0_out[j];
                if (xlr_valid_out) next_state = PASS2_KICK;
            end

            // --- Pass 2: silu = x * sigma ---
            PASS2_KICK: begin
                xlr_valid_in = 1'b1;
                xlr_mode     = 2'b10;
                for (int j = 0; j < N; j++) begin
                    xlr_x_in[j]   = x_saved[j];
                    xlr_aux_in[j] = pass1_out[j];
                end
                next_state = PASS2_WAIT;
            end
            PASS2_WAIT: begin
                xlr_mode = 2'b10;
                for (int j = 0; j < N; j++) begin
                    xlr_x_in[j]   = x_saved[j];
                    xlr_aux_in[j] = pass1_out[j];
                end
                if (xlr_valid_out) next_state = PASS3_KICK;
            end

            // --- Pass 3: y = silu * g ---
            PASS3_KICK: begin
                xlr_valid_in = 1'b1;
                xlr_mode     = 2'b11;
                for (int j = 0; j < N; j++) begin
                    xlr_x_in[j]   = pass2_out[j];
                    xlr_aux_in[j] = g_saved[j];
                end
                next_state = PASS3_WAIT;
            end
            PASS3_WAIT: begin
                xlr_mode = 2'b11;
                for (int j = 0; j < N; j++) begin
                    xlr_x_in[j]   = pass2_out[j];
                    xlr_aux_in[j] = g_saved[j];
                end
                if (xlr_valid_out) next_state = WRITE_RESULT;
            end

            // --- Write y_result to MEM1 line 0 (bytes 0..7, little-endian) ---
            WRITE_RESULT: begin
                to_mem[MEM1].addr     = 0;
                to_mem[MEM1].wr       = 1;
                // word0: y[3..0], word1: y[7..4]  (little-endian byte order)
                to_mem[MEM1].wdata[0] = {y_result[3], y_result[2], y_result[1], y_result[0]};
                to_mem[MEM1].wdata[1] = {y_result[7], y_result[6], y_result[5], y_result[4]};
                to_mem[MEM1].be[0]    = 4'hf;
                to_mem[MEM1].be[1]    = 4'hf;
                next_state = WRITE_DONE;
            end

            // --- Write done flag (word 7) to MEM1 line 1; cycle count (word 1) in sim only ---
            WRITE_DONE: begin
                to_mem[MEM1].addr     = 1;
                to_mem[MEM1].wr       = 1;
`ifdef RTL_SIM
                to_mem[MEM1].wdata[1] = cycle_count;
                to_mem[MEM1].be[1]    = 4'hf;
`endif
                to_mem[MEM1].wdata[7] = 32'd1;
                to_mem[MEM1].be[7]    = 4'hf;
                next_state = IDLE;
            end

            default: next_state = IDLE;

        endcase
    end

    // ─── Sequential: state register ───────────────────────────────
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) current_state <= IDLE;
        else        current_state <= next_state;
    end

`ifdef RTL_SIM
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            cycle_count <= '0;
        end else begin
            if (current_state == IDLE && next_state != IDLE)
                cycle_count <= 32'd1;
            else if (current_state != IDLE)
                cycle_count <= cycle_count + 32'd1;
        end
    end
`endif

    // ─── Sequential: data capture ─────────────────────────────────
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            for (int j = 0; j < N; j++) begin
                x_saved[j]   <= '0;
                g_saved[j]   <= '0;
                pass0_out[j] <= '0;
                pass1_out[j] <= '0;
                pass2_out[j] <= '0;
                y_result[j]  <= '0;
            end
        end else begin
            // Capture x from MEM0 line 0 (valid in X_SAMPLE) — little-endian bytes
            if (current_state == X_SAMPLE) begin
                x_saved[0] <= $signed(from_mem[MEM0].rdata[0][ 7: 0]);
                x_saved[1] <= $signed(from_mem[MEM0].rdata[0][15: 8]);
                x_saved[2] <= $signed(from_mem[MEM0].rdata[0][23:16]);
                x_saved[3] <= $signed(from_mem[MEM0].rdata[0][31:24]);
                x_saved[4] <= $signed(from_mem[MEM0].rdata[1][ 7: 0]);
                x_saved[5] <= $signed(from_mem[MEM0].rdata[1][15: 8]);
                x_saved[6] <= $signed(from_mem[MEM0].rdata[1][23:16]);
                x_saved[7] <= $signed(from_mem[MEM0].rdata[1][31:24]);
            end

            // Capture g from MEM0 line 1 (valid in G_SAMPLE)
            if (current_state == G_SAMPLE) begin
                g_saved[0] <= $signed(from_mem[MEM0].rdata[0][ 7: 0]);
                g_saved[1] <= $signed(from_mem[MEM0].rdata[0][15: 8]);
                g_saved[2] <= $signed(from_mem[MEM0].rdata[0][23:16]);
                g_saved[3] <= $signed(from_mem[MEM0].rdata[0][31:24]);
                g_saved[4] <= $signed(from_mem[MEM0].rdata[1][ 7: 0]);
                g_saved[5] <= $signed(from_mem[MEM0].rdata[1][15: 8]);
                g_saved[6] <= $signed(from_mem[MEM0].rdata[1][23:16]);
                g_saved[7] <= $signed(from_mem[MEM0].rdata[1][31:24]);
            end

            // Capture pass outputs when valid_out fires
            if (current_state == PASS0_WAIT && xlr_valid_out)
                for (int j = 0; j < N; j++) pass0_out[j] <= xlr_y_out[j];

            if (current_state == PASS1_WAIT && xlr_valid_out)
                for (int j = 0; j < N; j++) pass1_out[j] <= xlr_y_out[j];

            if (current_state == PASS2_WAIT && xlr_valid_out)
                for (int j = 0; j < N; j++) pass2_out[j] <= xlr_y_out[j];

            if (current_state == PASS3_WAIT && xlr_valid_out)
                for (int j = 0; j < N; j++) y_result[j] <= xlr_y_out[j];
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

    // ─── Unused outputs ───────────────────────────────────────────
    assign host_regs_data_out  = '0;
    assign host_regs_valid_out = '0;

endmodule
