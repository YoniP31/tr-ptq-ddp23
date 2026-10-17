# Apps

Scope: the firmware apps of the platform. Audience: firmware users. Status: written for the ViT snapshot; the tensor library issues the old RMSNorm command, see [../../llama/hardware-spec.md](../../llama/hardware-spec.md#limitations).

Every app is a C program in `src/ips/pulpenix_sw/apps/<name>/<name>.c` that runs
on the RISC-V core and (usually) drives an XBOX accelerator. This page documents
each one: what it does, how to run it in **simulation** and on the **FPGA**, and
its flags.

For the shared build/run mechanics and global flags, see
[../build_and_run.md](../../platform/build_and_run.md). Reminders:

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
| [swiglu_test](#swiglu_test) | XLR1 INT8 SwiGLU accelerator | sim |
| [trsoc_test](#trsoc_test) | XLR2 single-tile pipeline: matmul + requant + VPU (GELU/Softmax/RMSNorm) | sim |
| [trsoc_matmul_test](#trsoc_matmul_test) | XLR2 **streaming matmul** (CMD=0x04), HW vs software | sim, FPGA |
| [tensor_test](#tensor_test) | `tr_tensor` software/HW tensor-library unit tests | sim |
| [rmsnorm_test](#rmsnorm_test) | RMSNorm op (HW VPU) unit test (cmd `0x03`, stale) | sim |
| [llama_rmsnorm_test](#llama_rmsnorm_test) | Llama tiled RMSNorm, bit-exact vs golden | sim |
| [flash_attn_test](#flash_attn_test) | Single-head flash-attention (CPU) unit test | sim |
| [vit_block_test](#vit_block_test) | One full ViT encoder block, in-TCDM weights | sim |
| [multi_block_test](#multi_block_test) | Several stacked encoder blocks | sim |
| [vit_inference](#vit_inference) | **Full 12-layer ViT-Tiny**, DDR-streamed weights + real image → class | sim, FPGA |
| [xlrtr_example1 / 2](#xlrtr_example1--xlrtr_example2) | Minimal XLR trigger/handshake examples | sim |
| [ascii_art](#ascii_art) | Prints ASCII art (UART sanity / fun) | sim, FPGA |
| [load_err_msg](#load_err_msg) | Prints a load-error banner (used by the loader flow) | — |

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

## swiglu_test
Drives **XLR1**, the INT8 (Q4.4) SwiGLU accelerator (4-pass exp/sigmoid/SiLU/gate).
- **Sim:** `ddp23_make APP=swiglu_test`
- **Expected:** prints `x_in`, `g_in`, the gated `y_out`, and the HW cycle count.
- **Flags:** none.

## trsoc_test
Drives **XLR2** (`xbox_xlr_trsoc`) in **single-tile** mode: one M×N matmul tile →
requantizer → nonlinear VPU. Exercises GELU / Softmax / RMSNorm and the linear
(matmul) path.
- **Sim:** `ddp23_make APP=trsoc_test`
- **Flags:** none.
- **Full page:** [trsoc_test.md](trsoc_test.md)

## trsoc_matmul_test
Validates the **streaming matmul** (`CMD=0x04`, the `tr_matmul_ctrl` sequencer that
tiles an arbitrary matmul across the MAC array) — `tr_matmul_hw` vs a software
reference, across several shapes. This is the correctness gate for the hardware
matmul used by `vit_inference`.
- **Sim:** `ddp23_make APP=trsoc_matmul_test`
- **FPGA:** `comp/load/execute` — expect `ALL MATMUL_HW TESTS PASSED`, `total HW timeouts = 0`.
- **Flags:** none. (No DDR needed — runs anywhere the XBOX is present.)
- **Full page:** [trsoc_matmul_test.md](trsoc_matmul_test.md)

## tensor_test
Unit tests for the `tr_tensor` library (matmul, requant, the fused matmul+VPU ops).
- **Sim:** `ddp23_make APP=tensor_test`
- **Flags:** `-DTR_SCALAR_FALLBACK` to test the software path.

## rmsnorm_test
Focused unit test for the RMSNorm op on the hardware VPU.
- **Sim:** `ddp23_make APP=rmsnorm_test`
- **Note:** the HW RMSNorm has a valid input range (per-8-group Σx² ≳ 3000) — see [known_issues.md](../../platform/known_issues.md).

## llama_rmsnorm_test
Llama RMSNorm through the host-sequenced tiled commands (`tr_rmsnorm_row`, cmds `0x07`..`0x0A`): 9 rows from the golden package
(two real Llama rows, n = 2048, and synthetic rows of n = 8 to 2048 covering the growth branch), compared bit-exactly.
- **Sim:** `ddp23_make APP=llama_rmsnorm_test` (regenerate data: `python3 tools/scripts/testgen/gen_llama_rmsnorm.py`)
- **Note:** `rmsnorm_test` above uses the removed single-tile command `0x03` and does not run on the current RTL; see [hardware spec](../../llama/hardware-spec.md#limitations).

## flash_attn_test
Unit test for `tr_flash_attn_query`, the single-head online-softmax attention
(CPU) used as the reference for the hardware attention.
- **Sim:** `ddp23_make APP=flash_attn_test`
- **Flags:** none.

## vit_block_test
Runs **one** complete pre-norm ViT encoder block (RMSNorm → QKV → attention →
O-proj → FFN) with weights held in TCDM. The building block validated before
stacking layers.
- **Sim:** `ddp23_make APP=vit_block_test` (generate vectors first — see full page)
- **Flags:** global `TR_USE_HW_MATMUL` / `TR_SCALAR_FALLBACK`.
- **Full page:** [vit_block_test.md](vit_block_test.md)

## multi_block_test
Stacks several encoder blocks to check inter-block dataflow (residuals,
activation scales) before the full model.
- **Sim:** `ddp23_make APP=multi_block_test` (generate vectors first — see full page)
- **Flags:** global tensor-lib flags.
- **Full page:** [multi_block_test.md](multi_block_test.md)

## vit_inference
The flagship app: the **full 12-layer ViT-Tiny INT8 model**, weights streamed from
DDR, a real image quantized into the patch stream, run end-to-end on the
accelerator to produce a class. Detailed page: **[vit_inference.md](vit_inference.md)**.
- **Sim:** `ddp23_make APP=vit_inference INCDIR="-DSIM_QUICK_TEST"` (1 block, synthetic input).
- **FPGA:** prepare weights + image (see [../build_and_run.md](../../platform/build_and_run.md) §4), then `comp/load/execute`.
- **Flags:** `SIM_QUICK_TEST`, `VIT_FULL_RUN`, `DDR_LOAD_BYTES`, `TR_PROFILE_PHASES`, `TR_ATTN_DEBUG`, plus the global tensor-lib flags — all in [vit_inference.md](vit_inference.md).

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
