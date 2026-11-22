# tr-ptq-ddp23

The TR-PTQ transformer accelerator integrated into **ddp23_pnx**, a RISC-V SoC simulation and FPGA environment built
around the [PULPenix](https://github.com/pulp-platform/pulpino) open-source platform (the DDP23 digital design course
lab). The environment extends PULPenix with a hardware accelerator framework (XBOX); the TR-PTQ accelerator is one
XBOX slot and runs the nonlinear operators of INT8 Llama inference (Llama-3.2-1B, validated on Llama-3.2-3B and Llama-3.1-8B).

| Branch | Content |
|---|---|
| `main` | development continues here, starting from the frozen Llama design below |
| `LLAMA-20261121` (frozen, tag `llama-freeze-20261121`) | Llama on the shared VPU: tiled RMSNorm, two-pass SwiGLU, softmax tile; see [docs/llama](docs/llama/overview.md). The design and results of the thesis |
| `ISCAS-20261013` | frozen ViT-Tiny snapshot with the paper-era RTL; ViT, GELU and the MX variant live only there |

---

## What is in this repository

| Path | Description |
|---|---|
| `src/ips/pulpenix/` | PULPenix SoC — RI5CY RISC-V core, memories, peripherals |
| `src/ips/xbox/` | XBOX accelerator framework — 4 XLR slots sharing 2 SRAMs |
| `src/ips/tr_ptq/` | Transformer quantized accelerator RTL (submodule) — `tr_soc_top_int`, `tr_nonlinear_vpu` (softmax, RMSNorm, SwiGLU) |
| `src/ips/pulpenix_sw/apps/` | C applications compiled and loaded into the SoC |
| `src/tb/` | Simulation testbench, Makefile, TCL probing scripts |
| `toolchain/` | Placeholder for the RISC-V GCC toolchain (not in git — see setup) |
| `tools/` | Host-side Python: reference models, Llama study scripts, test-vector generators — see [tools/README.md](tools/README.md) |
| `fpga/` | Quartus project, synthesis scripts, board bring-up — see [docs/platform/fpga_synthesis.md](docs/platform/fpga_synthesis.md) |
| `docs/` | Documentation, indexed in [docs/README.md](docs/README.md) |

### Accelerators (XBOX slots)

| Slot | Module | Function |
|---|---|---|
| XLR0 | `xbox_xlr_aa` | Example / reference accelerator |
| XLR1 | - | unused (the former standalone SwiGLU accelerator was replaced by the shared VPU in XLR2) |
| XLR2 | `xbox_xlr_trsoc` | Full tr_soc pipeline — INT8 matmul tile (M=4, N=8) + requantizer + nonlinear VPU (softmax, RMSNorm, SwiGLU) |
| XLR3 | `xbox_xlr_dma` | Intra-SRAM line copy engine (DMA) — used for weight tiling and double-buffering |

All four XLRs share two 256-line × 32-byte SRAM banks via `xbox_mfarm` (priority arbitration) and are instantiated and muxed inside `xbox_xfarm`. See [docs/platform/hardware_matmul.md](docs/platform/hardware_matmul.md) for the matmul datapath.

---

## Quick start

> First-time setup? See [docs/platform/setup.md](docs/platform/setup.md) before running anything below.

Open a terminal on the Enics lab system:

```csh
generic
source $DDP23_USER_WS/ddp23_pulpenix/ddp23_pnx/nx_setup.sh
cd $PULP_ENV/../sim
```

### Run the hello-world smoke test

```csh
ddp23_make APP=helloworld
```

Expected output:
```
HELLO DDP24
--- FINISH ---
```

### Run the Llama RMSNorm test

```csh
ddp23_make APP=llama_rmsnorm_test
```

Expected: `=== RESULTS: 9 passed, 0 failed ===` (nine golden rows, bit-exact).

### Run an app on the FPGA

With the board programmed (see [FPGA synthesis](docs/platform/fpga_synthesis.md)), from the
Windows `runspace`:

```powershell
ddp23_comp_app  helloworld     # cross-compile
ddp23_load_app  helloworld     # stream over UART
ddp23_execute                  # run + console
```

The full build/run reference (sim + FPGA, every flag, data prep) is
**[docs/platform/build_and_run.md](docs/platform/build_and_run.md)**.

### Adding your own app

1. Create a folder under `src/ips/pulpenix_sw/apps/<your_app>/`
2. Add a `<your_app>.c` source file
3. Run `ddp23_make APP=<your_app>` (sim) — see [docs/platform/apps.md](docs/platform/apps.md) for existing apps

---

## Documentation

Index: [docs/README.md](docs/README.md).

| Area | Start here |
|---|---|
| Set up and run (simulation and FPGA) | [docs/platform/setup.md](docs/platform/setup.md), [docs/platform/build_and_run.md](docs/platform/build_and_run.md) |
| Llama on the VPU (frozen design and results) | [docs/llama/ROADMAP.md](docs/llama/ROADMAP.md), [docs/llama/overview.md](docs/llama/overview.md) |
| Firmware apps | [docs/platform/apps.md](docs/platform/apps.md) |
| Host-side Python (models, vectors, weights) | [tools/README.md](tools/README.md) |
| Accelerator RTL (submodule) | [src/ips/tr_ptq/README.md](src/ips/tr_ptq/README.md) |
