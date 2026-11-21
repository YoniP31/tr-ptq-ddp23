# Apps

Scope: the firmware apps of the platform. Audience: firmware users. Status: current.

Every app is a C program in `src/ips/pulpenix_sw/apps/<name>/<name>.c` that runs
on the RISC-V core and (usually) drives an XBOX accelerator. This page documents
each one: what it does, how to run it in **simulation** and on the **FPGA**, and
its flags.

For the shared build/run mechanics and global flags, see
[build_and_run.md](build_and_run.md). Reminders:

- **Sim:** `ddp23_make APP=<name>` (C defines via `INCDIR="-D…"`, RTL defines via `XRUN_FLAGS="+define+…"`).
- **FPGA:** `ddp23_comp_app <name>` → `ddp23_load_app <name>` → `ddp23_execute` (C defines via `$env:APP_CDEFINES`).

Most test apps are **sim-only** (they self-check against expected values printed
inline). Apps marked **FPGA** are meant to run on the board.

| App | Purpose | Targets |
|---|---|---|
| [helloworld](#helloworld) | Minimal "does the core boot and print" smoke test | sim, FPGA |
| [hello_ddp23](#hello_ddp23) | Hello variant / hex-file load demo | sim |
| [hello_ddr](#hello_ddr) | Exercise the DDR interface (real or pseudo model) | sim |
| [hello_gpp_xbox](#hello_gpp_xbox) | Access XBOX host registers over APB | sim |
| [ddr_loopback_test](#ddr_loopback_test) | Write/read DDR, verify integrity | sim, FPGA |
| [xbox_tcm_access_test](#xbox_tcm_access_test) | CPU read/write of the XBOX SRAM (mfarm) | sim |
| [dma_test](#dma_test) | XLR3 intra-SRAM copy engine | sim |
| [trsoc_matmul_test](#trsoc_matmul_test) | XLR2 streaming matmul (CMD=0x04), HW vs software | sim, FPGA |
| [llama_rmsnorm_test](#llama_rmsnorm_test) | Llama tiled RMSNorm, bit-exact vs golden | sim |
| [llama_swiglu_test](#llama_swiglu_test) | Llama two-pass SwiGLU vs golden (checksum) | sim |
| [llama_softmax_test](#llama_softmax_test) | Llama softmax tile (probabilities and z) vs golden | sim |
| [llama_attention_test](#llama_attention_test) | Llama multi-head GQA attention (`tr_attention`), int8 in and out | sim |
| [llama_attn_test](#llama_attn_test) | Llama attention row: VPU tiles plus integer CPU steps vs the bit-exact model | sim |
| [xlrtr_example1 / 2](#xlrtr_example1--xlrtr_example2) | Minimal XLR trigger/handshake examples | sim |
| [ascii_art](#ascii_art) | Prints ASCII art (UART sanity) | sim, FPGA |
| [load_err_msg](#load_err_msg) | Prints a load-error banner (used by the loader flow) | - |

---

## helloworld
Minimal smoke test — boots the core and prints a banner. Use it to confirm the
toolchain, sim, or a freshly programmed board are alive.
- **Sim:** `ddp23_make APP=helloworld` → `HELLO DDP24` / `--- FINISH ---`
- **FPGA:** `ddp23_comp_app helloworld` → `ddp23_load_app helloworld` → `ddp23_execute`
- **Flags:** none.

## hello_ddp23
Hello-world variant that also demonstrates loading a byte vector from a hex file.
- **Sim:** `ddp23_make APP=hello_ddp23`
- **Flags:** none.

## hello_ddr
Exercises the DDR interface. Requires a DDR model define.
- **Sim (real DDR2 model):** `ddp23_make APP=hello_ddr XRUN_FLAGS="+define+DDR_INTRFC"`
- **Sim (fast pseudo-DDR):** `ddp23_make APP=hello_ddr XRUN_FLAGS="+define+DDR_INTRFC+PSD_DDR"`
- **Flags:** `DDR_INTRFC` (RTL) enables the DDR controller/pins; `PSD_DDR` swaps in the fast functional model.

## hello_gpp_xbox
Reads/writes the XBOX `host_regs` register file over the APB bus — the control
path every accelerator uses.
- **Sim:** `ddp23_make APP=hello_gpp_xbox`
- **Flags:** none.

## ddr_loopback_test
Writes a known pattern to DDR and reads it back to verify the controller and
address mapping. The go-to test when bringing DDR up on a board.
- **Sim:** `ddp23_make APP=ddr_loopback_test XRUN_FLAGS="+define+DDR_INTRFC"`
- **FPGA:** standard `comp/load/execute` (the board's DDR2 is real).
- **Flags:** `DDR_INTRFC` (RTL) in sim.

## xbox_tcm_access_test
CPU-side read/write of the XBOX shared SRAM (`xbox_mfarm`) at `0x0020_0000` — the
memory every accelerator reads its inputs from and writes results to.
- **Sim:** `ddp23_make APP=xbox_tcm_access_test`
- **Flags:** none.

## dma_test
Drives **XLR3**, the intra-SRAM line-copy engine (`tr_dma_copy`) used for weight
tiling / double-buffering. Copies lines within/between the two SRAM banks and checks them.
- **Sim:** `ddp23_make APP=dma_test`
- **Flags:** none.

## trsoc_matmul_test
Validates the **streaming matmul** (`CMD=0x04`, the `tr_matmul_ctrl` sequencer that
tiles an arbitrary matmul across the MAC array) — `tr_matmul_hw` vs a software
reference, across several shapes. This is the correctness gate for the hardware matmul.
- **Sim:** `ddp23_make APP=trsoc_matmul_test`
- **FPGA:** `comp/load/execute` — expect `ALL MATMUL_HW TESTS PASSED`, `total HW timeouts = 0`.
- **Flags:** none. (No DDR needed — runs anywhere the XBOX is present.)
- **Full page:** [trsoc_matmul_test.md](trsoc_matmul_test.md)

## llama_rmsnorm_test
Llama RMSNorm through the host-sequenced tiled commands (`tr_rmsnorm_row`, cmds `0x07`..`0x0A`): 9 rows from the golden package
(two real Llama rows, n = 2048, and synthetic rows of n = 8 to 2048 covering small means and saturation), 12-bit Q6.6 codes read as int16 halfwords, compared bit-exactly with `vpu_ops.HW`.
- **Sim:** `ddp23_make APP=llama_rmsnorm_test` (regenerate data: `python3 tools/scripts/testgen/gen_llama_rmsnorm.py`)

## llama_swiglu_test
Llama SwiGLU through the host-sequenced two-pass commands (`tr_swiglu_row`, cmds `0x05`/`0x06`, `0x0B`, `0x05`/`0x0C`): one real Llama row
(n = 8192) and five synthetic rows (n = 8 to 1024, one at the gain cap), 12-bit codes (int16 halfwords) compared through a position-weighted checksum plus the row gain.
- **Sim:** `ddp23_make APP=llama_swiglu_test` (regenerate data: `python3 tools/scripts/testgen/gen_llama_swiglu.py`)
- **Limit:** the embedded data must stay under about 24 KB, see [known_issues.md](known_issues.md).

## llama_softmax_test
Llama softmax tile through command `0x01` (`tr_softmax_tile`): 900 real attention tiles (8 scores in Q4.4) from the golden package, compared
bit-exactly on the 8 probabilities (Q0.8) and the tile offset `z`.
- **Sim:** `ddp23_make APP=llama_softmax_test` (regenerate data: `python3 tools/scripts/testgen/gen_llama_softmax.py`)

## llama_attn_test
One head of causal attention for three query rows (n = 100, 37, 8 keys, D = 64): `tr_attn_codes` (scores to Q4.4 codes), `tr_attn_row` (VPU tiles, cross-tile
log-sum-exp, rescale, P times V in integers). Compared bit-exactly with `tools/models/attn_int.py`.
- **Sim:** `ddp23_make APP=llama_attn_test` (regenerate data: `python3 tools/scripts/testgen/gen_llama_attn.py`)
- **Host check of the integer helpers:** `python3 tools/scripts/llama32_1b/test_attn_int.py`

## llama_attention_test
Multi-head GQA causal attention through `tr_attention` (H = 4, Hkv = 2, D = 64, 40-key int8 cache, four query rows): CPU int8 score dot products, VPU softmax
tiles, integer log-sum-exp and P times V, per-channel requantization of the output to int8. All 16 (row, head) outputs compared bit-exactly with
`attention_int` in `tools/models/attn_int.py`.
- **Sim:** `ddp23_make APP=llama_attention_test` (regenerate data: `python3 tools/scripts/testgen/gen_llama_attention.py`)
- **Limits:** attended sequence up to `TR_ATTN_MAX_SEQ` (1024, static scratch); embedded data under about 24 KB.

## matmul_raw_test
Raw-accumulator matmul (`tr_matmul_hw_raw`) against an int32 reference: single tile, 8x16, 48x192, 64x128 (several row-tile blocks), and contractions of 1024 and 2048 columns (split into 896-column chunks). No startup delay, so it finishes in minutes.
- **Sim:** `ddp23_make APP=matmul_raw_test`

## llama_cycles_test
Cycle counts of the Llama building blocks (matmul from TCM and DDR, RMSNorm / SwiGLU rows, softmax tile, attention head, soft-float kernels), read from the core's cycle counter; select a section with `INCDIR="-DCY_SECTION=<1..6>"`, add `-DTR_PROFILE` for the split. Results and procedure: [cycle-counts](../llama/cycle-counts.md).
- **Sim:** `ddp23_make APP=llama_cycles_test INCDIR="-DCY_SECTION=1" XRUN_FLAGS="+define+DDR_INTRFC+PSD_DDR+SIM_PRELOAD_DDR"` (DDR image: `python3 tools/scripts/cycles/gen_ddr_hex.py`)

## llama_layer_ddr_test
The same layer and tokens as `llama_layer_test`, with the weights, row scales, gammas and RoPE tables in a pseudo-DDR image streamed through `load_from_ddr`.
- **Sim:** `ddp23_make APP=llama_layer_ddr_test XRUN_FLAGS="+define+DDR_INTRFC+PSD_DDR+SIM_PRELOAD_DDR"` (the image `ddr_sim_mem.hex` comes from `gen_llama_layer.py`)

## llama_layer_test
One decoder layer of a small Llama-shaped model (hidden 32, 2 query heads, 1 kv head, D = 16, ffn 64) over 20 tokens, run token by token through `tr_llama_layer`: float32 residual on the CPU, raw int8 matmuls on the MAC array, VPU RMSNorm / softmax tiles / SwiGLU, integer attention with the KV cache. Outputs compared bit-exactly (float32 bit patterns) with `tools/models/layer_fw.py`.
- **Sim:** `ddp23_make APP=llama_layer_test` (regenerate data: `python3 tools/scripts/testgen/gen_llama_layer.py`)

## xlrtr_example1 / xlrtr_example2
Minimal, heavily-commented examples of the XLR trigger/handshake and SRAM I/O —
the starting point for writing a new accelerator driver.
- **Sim:** `ddp23_make APP=xlrtr_example1` (or `2`)
- **Flags:** none.

## ascii_art
Prints ASCII art over UART — a quick, human-readable link/console sanity check.
- **Sim / FPGA:** standard commands.

## load_err_msg
A tiny image the loader flow can drop in to print a clear error banner; not run
directly.
