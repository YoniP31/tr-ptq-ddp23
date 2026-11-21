#!/usr/bin/env python3
"""Per-token cycle estimate of Llama decoding on the platform from the per-unit counts measured in RTL simulation
(docs/llama/cycle-counts.md). Usage: python3 cycle_model.py   (prints the table of that document; time at 300 MHz)."""
# per-unit costs (cycles) measured in RTL simulation (plain builds where available)
MM_DDR_TILE = (245296 - 6331) / 1024      # 16x2048 DDR, minus x staging: per 4x8 tile, incl. pack, DDR, fire, read
MM_TCM_TILE = (110018 - 6331) / 1024
X_BYTE = 25198 / 8192                     # activation staging, per byte per call
QD, DQ, GM, VEC, ROPE, RES, Q8 = 396.1, 289.6, 394.8, 17.6, 309.0, 80.0, 340.0
SW_CPU = 59440 / 64                       # gate codes + up quant_dyn + ffn_h, per ffn element (layer test)
ATT_OUT = 200.0                           # float rescale of the attention output, per element (layer test residual of the attn step)
CORR = 2500
def rms_vpu(n): return 216.5 * n / 8 + 185
def sw_vpu(n): return 402.0 * n / 8 + 135
def attn_head(n, D): return {64: 310.3 * n + 1400, 128: 538.3 * n + 2400}[D]
def mm(rows, cols, tile=MM_DDR_TILE): return rows * cols / 32 * tile + X_BYTE * cols
def dq(rows): return rows * (DQ + VEC)
def rms(n): return QD * n + rms_vpu(n) + CORR + (GM + VEC) * n

def layer(hid, H, Hkv, D, ffn, n, tile=MM_DDR_TILE):
    qd, kd = H * D, Hkv * D
    st = {}
    st["rms1"] = rms(hid)
    st["qkv"] = QD * hid + mm(qd, hid, tile) + mm(kd, hid, tile) * 2 + dq(qd + 2 * kd)
    st["rope"] = ROPE * (qd + kd) + VEC * 2 * D
    st["kvq"] = Q8 * (qd + 2 * kd)
    st["attn"] = H * attn_head(n, D) + ATT_OUT * qd
    st["o"] = QD * qd + mm(hid, qd, tile) + dq(hid) + RES * hid
    st["rms2"] = rms(hid)
    st["gu"] = QD * hid + 2 * mm(ffn, hid, tile) + dq(2 * ffn)
    st["swiglu"] = SW_CPU * ffn + sw_vpu(ffn)
    st["down"] = QD * ffn + mm(hid, ffn, tile) + dq(hid) + RES * hid
    tiles = (qd * hid + 2 * kd * hid + hid * qd + 3 * ffn * hid) / 32
    return st, tiles

def split(hid, H, Hkv, D, ffn, n):
    """cycles: matmul (MAC-array path incl. CPU staging), VPU operators (incl. CPU command issue), CPU float/int work."""
    qd, kd = H * D, Hkv * D
    tiles = (qd * hid + 2 * kd * hid + hid * qd + 3 * ffn * hid) / 32
    mmc = tiles * MM_DDR_TILE + X_BYTE * (3 * hid + qd + 2 * hid + ffn)
    att_mm = H * {64: 213.3, 128: 414.4}[D] * n          # score matmul (K cache packed from TCM)
    vpu = 2 * rms_vpu(hid) + sw_vpu(ffn) + H * (n / 8) * 261
    st, _ = layer(hid, H, Hkv, D, ffn, n)
    tot = sum(st.values())
    return tot, mmc + att_mm, vpu, tot - mmc - att_mm - vpu, tiles

V = 128256                                # vocabulary of the three models
def head(hid):                            # final RMSNorm, LM head matmul over the vocabulary (DDR), dequantize + argmax per row
    return rms(hid) + QD * hid + V * hid / 32 * MM_DDR_TILE + X_BYTE * hid * (V // hid) + V * (DQ + VEC + 20)

if __name__ == "__main__":
    print("| Model | Context | Cycles per layer (M) | matmul | VPU | CPU | MAC array busy | LM head (M) | Cycles per token (G) | s per token at 300 MHz |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for name, (hid, H, Hkv, D, ffn, L) in [("Llama-3.2-1B", (2048, 32, 8, 64, 8192, 16)), ("Llama-3.2-3B", (3072, 24, 8, 128, 8192, 28)),
                                           ("Llama-3.1-8B", (4096, 32, 8, 128, 14336, 32))]:
        for n in (256, 1024):
            tot, m, v, cpu, tiles = split(hid, H, Hkv, D, ffn, n)
            busy = (tiles + H * n / 4 * D / 8) * 4.3
            tok = tot * L + head(hid)
            print(f"| {name} | {n} | {tot/1e6:.1f} | {m/1e6:.1f} | {v/1e6:.2f} | {cpu/1e6:.1f} | {busy/1e6:.1f} | {head(hid)/1e6:.0f} | {tok/1e9:.2f} | {tok/300e6:.1f} |")
