// Host software model of the XLR2 slot: registers, the two SRAMs, command execution with the golden models (the HW2 flows: reciprocal-sqrt
// RMSNorm, symmetric-sigma SwiGLU, 12-bit result codes), and a file-backed DDR.
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>
#include <fstream>
#include <string>

#include "tr_math_model.hpp"

extern "C" {
#include "tr_host_model.h"
#include "ddr_lib.h"
}

extern "C" {
uint8_t  tr_host_mem[2][256][32];
uint32_t tr_host_regs[32];
}

namespace {
// controller state kept between commands
int32_t  rms_S = 0;
uint32_t rms_inv = 0;
int32_t  sw_silu_s[8];
int32_t  sw_max = 0;
int      sw_e = 0;

int8_t  *line0(int mem, int line) { return reinterpret_cast<int8_t *>(tr_host_mem[mem][line]); }
int32_t  word(int mem, int line, int w) { int32_t v; std::memcpy(&v, &tr_host_mem[mem][line][w * 4], 4); return v; }
void     put_word(int mem, int line, int w, int32_t v) { std::memcpy(&tr_host_mem[mem][line][w * 4], &v, 4); }

// the 8 staged values: lanes 0..3 through the requantizer from c_vec (MEM0 line 5 words 2..5), lanes 4..7 from ext_sram_b (MEM0 line 6)
void staged(int8_t x[8]) {
    const int32_t mult = (int32_t)tr_host_regs[2];
    const int shift = (int)(tr_host_regs[3] & 63);
    for (int i = 0; i < 4; i++) x[i] = quant_model((int64_t)word(0, 5, 2 + i), mult, shift);
    for (int i = 4; i < 8; i++) x[i] = (int8_t)tr_host_mem[0][6][i];
}

void matmul() {
    const int RT = (int)tr_host_regs[4], CT = (int)tr_host_regs[5];
    const bool raw = tr_host_regs[7] & 1;
    for (int rt = 0; rt < RT; rt++) {
        int64_t acc[4] = {0, 0, 0, 0};
        for (int ct = 0; ct < CT; ct++) {
            const int8_t *a = line0(0, 16 + rt * CT + ct);
            const int8_t *b = line0(1, 16 + ct);
            for (int m = 0; m < 4; m++)
                for (int k = 0; k < 8; k++) acc[m] += (int64_t)a[8 * m + k] * (int64_t)b[k];
        }
        if (raw) {
            for (int m = 0; m < 4; m++) put_word(1, 128 + (rt >> 1), (rt & 1) * 4 + m, (int32_t)acc[m]);
        } else {
            for (int m = 0; m < 4; m++)
                tr_host_mem[1][128 + rt][m] = (uint8_t)quant_model(acc[m], (int32_t)tr_host_regs[2], (int)(tr_host_regs[3] & 63));
        }
    }
}
}  // namespace

extern "C" void tr_host_fire(void) {
    const int cmd = (int)(tr_host_regs[0] & 0xFF);
    int8_t x[8];
    switch (cmd) {
    case 0x04:
        matmul();
        break;
    case 0x01: {                                    // softmax tile: probabilities and z
        staged(x);
        uint8_t p[8]; int8_t z;
        softmax_hw_model_ex(x, p, &z);
        std::memcpy(tr_host_mem[1][4], p, 8);
        put_word(1, 4, 2, (int32_t)z);
        break;
    }
    case 0x05:                                      // SwiGLU silu group (gate)
        staged(x);
        for (int i = 0; i < 8; i++) sw_silu_s[i] = sw2_silu(x[i]);
        break;
    case 0x06:                                      // SwiGLU running max of |silu * up|
        staged(x);
        for (int i = 0; i < 8; i++) { int32_t a = sw_abs_prod(sw_silu_s[i], x[i]); if (a > sw_max) sw_max = a; }
        break;
    case 0x0B:                                      // row gain, consumes the max
        sw_e = sw2_gain(sw_max);
        sw_max = 0;
        put_word(1, 4, 2, (int32_t)sw_e);
        break;
    case 0x0C:                                      // SwiGLU apply
        staged(x);
        {
            int16_t y[8];                           // 12-bit codes as sign-extended halfwords (words 0-3 of the result line, like xbox_xlr_trsoc)
            for (int i = 0; i < 8; i++) y[i] = sw2_apply(sw_silu_s[i], x[i], sw_e);
            std::memcpy(tr_host_mem[1][4], y, 16);
        }
        break;
    case 0x07: case 0x08:                           // RMSNorm sum of squares (0x07 clears)
        staged(x);
        rms_S = rms_acc_tile(x, rms_S, cmd == 0x07);
        break;
    case 0x09:                                      // RMSNorm scale
        rms_inv = rms2_scale(rms_S, (int)(tr_host_regs[6] & 31));
        break;
    case 0x0A: {                                    // RMSNorm apply
        staged(x);
        int16_t y[8];                               // 12-bit Q5.7 codes as sign-extended halfwords
        rms2_apply_tile(x, rms_inv, y);
        std::memcpy(tr_host_mem[1][4], y, 16);
        break;
    }
    default:
        std::fprintf(stderr, "tr_host_fire: unsupported command 0x%02x\n", cmd);
        std::exit(2);
    }
    put_word(1, 5, 7, 1);                           // done flag
}

// ---- file-backed DDR -------------------------------------------------------------------------------------------------------
static std::vector<uint8_t> ddr_bytes;
static FILE *ddr_file = nullptr;                    // raw image: read on demand (the model image is 1.8 GB)

extern "C" int tr_host_ddr_open_bin(const char *path) {
    ddr_file = std::fopen(path, "rb");
    return ddr_file ? 0 : -1;
}

extern "C" int tr_host_ddr_open_hex(const char *path) {
    std::ifstream f(path);
    if (!f) return -1;
    std::string line;
    bool first = true;
    ddr_bytes.clear();
    while (std::getline(f, line)) {
        if (first) { first = false; continue; }     // leading padding line (ddr_lib reads at address + 16)
        if (line.size() < 32) continue;
        for (int i = 0; i < 16; i++) ddr_bytes.push_back((uint8_t)std::strtoul(line.substr(2 * (15 - i), 2).c_str(), nullptr, 16));
    }
    ddr_bytes.resize(ddr_bytes.size() + 64, 0);
    return 0;
}

extern "C" char init_ddr(void) {
    if (!ddr_file && ddr_bytes.empty()) {
        const char *p = std::getenv("TR_HOST_DDR_HEX");
        if (p) tr_host_ddr_open_hex(p);
    }
    return 1;
}

extern "C" void load_from_ddr(volatile unsigned int *dst, volatile unsigned int addr, int num_words, char) {
    const size_t n = (size_t)(num_words / 4) * 16;
    if (ddr_file) {
        if (fseeko(ddr_file, (off_t)addr, SEEK_SET) || std::fread((void *)dst, 1, n, ddr_file) != n) {
            std::fprintf(stderr, "load_from_ddr: read of %zu bytes at %u failed\n", n, (unsigned)addr);
            std::exit(3);
        }
        return;
    }
    if ((size_t)addr + n > ddr_bytes.size()) { std::fprintf(stderr, "load_from_ddr: address %u out of range\n", (unsigned)addr); std::exit(3); }
    std::memcpy((void *)dst, &ddr_bytes[addr], n);
}

extern "C" void store_to_ddr(volatile unsigned int *, volatile unsigned int, int, char) {
    std::fprintf(stderr, "store_to_ddr is not modelled on the host\n");
    std::exit(4);
}
