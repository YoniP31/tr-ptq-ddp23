// XLR3: Intra-SRAM copy engine (DMA)
//
// Copies N full SRAM lines from (src_mem, src_start_line) to
// (dst_mem, dst_start_line) at one line per read+write cycle pair.
//
// Protocol (CPU):
//   1. Write descriptor to MEM0 line 1:
//        word 0: {22'b0, src_mem[1:0], src_line[7:0]}
//        word 1: {22'b0, dst_mem[1:0], dst_line[7:0]}
//        word 2: {24'b0, num_lines[7:0]}
//   2. Clear done flag: write 0 to MEM1 line 0 word 7
//   3. Trigger: write anything to MEM0 line 0 word 0 (address 19'h00000)
//   4. Poll done: read MEM1 line 0 word 7 != 0
//
// Trigger address: MEM0 line 0 word 0 = 0*1024*32 + 0*32 + 0 = 19'h00000
// Done address:    MEM1 line 0 word 7 = 1*1024*32 + 0*32 + 7*4 = 19'h0801C
//
// Cross-bank copy (src_mem != dst_mem): fastest path, no SRAM bus conflict.
// Same-bank copy  (src_mem == dst_mem): read and write alternate — still correct.

`timescale 1ns/1ps
module xbox_xlr_dma #(
    parameter NUM_MEMS           = 2,
    parameter LOG2_LINES_PER_MEM = 8
)(
    input  clk, rst_n,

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

    // ── Constants ─────────────────────────────────────────────────────────────
    localparam [18:0] CMD_TRIG_ADDR = 19'h00000; // MEM0 line 0 word 0
    localparam int    MEM0 = 0, MEM1 = 1;
    localparam [LOG2_LINES_PER_MEM-1:0] LINE_DESC   = 8'd1; // descriptor in MEM0
    localparam [LOG2_LINES_PER_MEM-1:0] LINE_STATUS = 8'd0; // done flag in MEM1

    // ── FSM ───────────────────────────────────────────────────────────────────
    typedef enum logic [3:0] {
        IDLE,
        READ_DESC, DESC_WAIT, DESC_SAMPLE,
        COPY_READ, READ_WAIT, READ_SAMPLE,
        COPY_WRITE,
        CHECK_MORE,
        WRITE_DONE
    } state_t;

    state_t state, next_state;

`ifdef RTL_SIM
    logic [31:0] cycle_count;
`endif

    // ── Descriptor registers ──────────────────────────────────────────────────
    logic [1:0]                      src_mem_r, dst_mem_r;
    logic [LOG2_LINES_PER_MEM-1:0]  src_line_r, dst_line_r, num_lines_r;
    logic [LOG2_LINES_PER_MEM-1:0]  line_ctr;
    logic [7:0][31:0]               line_buf;   // one full SRAM line

    logic trig_detected;
    assign trig_detected = trig_soc_xmem_wr && (trig_soc_xmem_wr_addr == CMD_TRIG_ADDR);

    // ── Memory drive structure ────────────────────────────────────────────────
    typedef struct packed {
        logic [LOG2_LINES_PER_MEM-1:0] addr;
        logic [7:0][31:0]              wdata;
        logic [31:0]                   be;
        logic                          rd;
        logic                          wr;
    } mem_cmd_t;

    mem_cmd_t to_mem [NUM_MEMS];

    always_comb begin
        for (int m = 0; m < NUM_MEMS; m++) begin
            xlr_mem_addr [m] = to_mem[m].addr;
            xlr_mem_wdata[m] = to_mem[m].wdata;
            xlr_mem_be   [m] = to_mem[m].be;
            xlr_mem_rd   [m] = to_mem[m].rd;
            xlr_mem_wr   [m] = to_mem[m].wr;
        end
    end

    // ── FSM: next state ───────────────────────────────────────────────────────
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) state <= IDLE;
        else        state <= next_state;
    end

    // ── FSM: combinational output + next state ────────────────────────────────
    always_comb begin
        next_state = state;

        for (int m = 0; m < NUM_MEMS; m++) begin
            to_mem[m].addr  = '0;
            to_mem[m].wdata = '0;
            to_mem[m].be    = '0;
            to_mem[m].rd    = '0;
            to_mem[m].wr    = '0;
        end

        case (state)
            IDLE: begin
                if (trig_detected) next_state = READ_DESC;
            end

            READ_DESC: begin
                to_mem[MEM0].addr = LINE_DESC;
                to_mem[MEM0].rd   = 1;
                next_state = DESC_WAIT;
            end

            DESC_WAIT: begin
                // hold address; rdata valid next cycle
                to_mem[MEM0].addr = LINE_DESC;
                to_mem[MEM0].rd   = 1;
                next_state = DESC_SAMPLE;
            end

            DESC_SAMPLE: begin
                // rdata from xlr_mem_rdata[MEM0] latched in always_ff below
                next_state = COPY_READ;
            end

            COPY_READ: begin
                to_mem[src_mem_r].addr = src_line_r + line_ctr;
                to_mem[src_mem_r].rd   = 1;
                next_state = READ_WAIT;
            end

            READ_WAIT: begin
                to_mem[src_mem_r].addr = src_line_r + line_ctr;
                to_mem[src_mem_r].rd   = 1;
                next_state = READ_SAMPLE;
            end

            READ_SAMPLE: begin
                next_state = COPY_WRITE;
            end

            COPY_WRITE: begin
                to_mem[dst_mem_r].addr  = dst_line_r + line_ctr;
                to_mem[dst_mem_r].wdata = line_buf;
                to_mem[dst_mem_r].be    = 32'hFFFFFFFF;
                to_mem[dst_mem_r].wr    = 1;
                next_state = CHECK_MORE;
            end

            CHECK_MORE: begin
                if (line_ctr == (num_lines_r - 1'b1))
                    next_state = WRITE_DONE;
                else
                    next_state = COPY_READ;
            end

            WRITE_DONE: begin
                to_mem[MEM1].addr        = LINE_STATUS;
                to_mem[MEM1].wdata[7]    = 32'd1;   // word 7 = done flag
                to_mem[MEM1].be[7*4 +: 4] = 4'hF;
`ifdef RTL_SIM
                to_mem[MEM1].wdata[6]    = cycle_count;
                to_mem[MEM1].be[6*4 +: 4] = 4'hF;
`endif
                to_mem[MEM1].wr          = 1;
                next_state = IDLE;
            end
        endcase
    end

    // ── FSM: registered data latching ─────────────────────────────────────────
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            src_mem_r   <= '0;
            dst_mem_r   <= '0;
            src_line_r  <= '0;
            dst_line_r  <= '0;
            num_lines_r <= '0;
            line_ctr    <= '0;
            line_buf    <= '0;
        end else begin
            case (state)
                DESC_SAMPLE: begin
                    src_mem_r   <= xlr_mem_rdata[MEM0][0][1:0];
                    src_line_r  <= xlr_mem_rdata[MEM0][0][9:2];
                    dst_mem_r   <= xlr_mem_rdata[MEM0][1][1:0];
                    dst_line_r  <= xlr_mem_rdata[MEM0][1][9:2];
                    num_lines_r <= xlr_mem_rdata[MEM0][2][7:0];
                    line_ctr    <= '0;
                end
                READ_SAMPLE: begin
                    line_buf <= xlr_mem_rdata[src_mem_r];
                end
                CHECK_MORE: begin
                    if (line_ctr != (num_lines_r - 1'b1))
                        line_ctr <= line_ctr + 1'b1;
                end
                default: ;
            endcase
        end
    end

`ifdef RTL_SIM
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) cycle_count <= '0;
        else if (state == IDLE && trig_detected) cycle_count <= '0;
        else if (state != IDLE) cycle_count <= cycle_count + 1;
    end
`endif

    // ── host_regs: not used by XLR3 ──────────────────────────────────────────
    assign host_regs_data_out  = '0;
    assign host_regs_valid_out = '0;

    // ── Simulation diagnostics ────────────────────────────────────────────────
`ifdef RTL_SIM
    always_ff @(posedge clk) begin
        case (state)
            IDLE: begin
                if (trig_detected)
                    $display("%0t XLR3 TRIGGER detected", $time);
            end
            DESC_SAMPLE: begin
                $display("%0t XLR3 DESC_SAMPLE: raw_w0=%08h w1=%08h w2=%08h => src_mem=%0d src_line=%0d dst_mem=%0d dst_line=%0d num=%0d",
                    $time,
                    xlr_mem_rdata[MEM0][0], xlr_mem_rdata[MEM0][1], xlr_mem_rdata[MEM0][2],
                    xlr_mem_rdata[MEM0][0][1:0], xlr_mem_rdata[MEM0][0][9:2],
                    xlr_mem_rdata[MEM0][1][1:0], xlr_mem_rdata[MEM0][1][9:2],
                    xlr_mem_rdata[MEM0][2][7:0]);
            end
            READ_SAMPLE: begin
                $display("%0t XLR3 READ_SAMPLE: src_mem=%0d line_ctr=%0d rdata_w0=%08h w1=%08h w2=%08h (rd_s_gated=%0b)",
                    $time, src_mem_r, line_ctr,
                    xlr_mem_rdata[src_mem_r][0], xlr_mem_rdata[src_mem_r][1], xlr_mem_rdata[src_mem_r][2],
                    xlr_mem_rdata[src_mem_r] !== '0 ? 1 : 0);
            end
            COPY_WRITE: begin
                $display("%0t XLR3 COPY_WRITE: dst_mem=%0d dst_line=%0d line_ctr=%0d buf_w0=%08h w1=%08h w2=%08h",
                    $time, dst_mem_r, dst_line_r + line_ctr, line_ctr,
                    line_buf[0], line_buf[1], line_buf[2]);
            end
            WRITE_DONE: begin
                $display("%0t XLR3 WRITE_DONE: operation complete", $time);
            end
            default: ;
        endcase
    end
`endif

endmodule