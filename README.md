# ddp23_pulpenix

A RISC-V SoC simulation and FPGA environment built around the [PULPenix](https://github.com/pulp-platform/pulpino) open-source platform, extended with a custom hardware accelerator framework (XBOX) and INT8 neural-network compute blocks.

The project serves as the hardware lab environment for the DDP23 digital design course. Students write C applications that run on the embedded RISC-V core and interact with programmable accelerators via a memory-mapped interface, bridging software and RTL design.

---

## What is in this repository

| Path | Description |
|---|---|
| `src/ips/pulpenix/` | PULPenix SoC — RI5CY RISC-V core, memories, peripherals |
| `src/ips/xbox/` | XBOX accelerator framework — 4 XLR slots sharing 2 SRAMs |
| `src/ips/tr_ptq/` | Transformer quantized accelerator RTL (submodule) — `tr_soc_top_int`, `tr_nonlinear_vpu` (GELU/Softmax/RMSNorm), `tr_swiglu`, … |
| `src/ips/pulpenix_sw/apps/` | C applications compiled and loaded into the SoC |
| `src/tb/` | Simulation testbench, Makefile, TCL probing scripts |
| `toolchain/` | Placeholder for the RISC-V GCC toolchain (not in git — see setup) |
| `tools/` | Host-side Python: reference models, test-vector generators, weight prep — see [tools/README.md](tools/README.md) |
| `fpga/` | Quartus project, synthesis scripts, board bring-up — see [docs/fpga_synthesis.md](docs/fpga_synthesis.md) |
| `docs/` | Detailed guides |

### Accelerators (XBOX slots)

| Slot | Module | Function |
|---|---|---|
| XLR0 | `xbox_xlr_aa` | Example / reference accelerator |
| XLR1 | `xbox_xlr_swiglu` | INT8 Q4.4 SwiGLU (4-pass: exp, sigmoid, SiLU, gate) |
| XLR2 | `xbox_xlr_trsoc` | Full tr_soc pipeline — INT8 matmul tile (M=4, N=8) + requantizer + nonlinear VPU (GELU, Softmax, RMSNorm) |
| XLR3 | `xbox_xlr_dma` | Intra-SRAM line copy engine (DMA) — used for weight tiling and double-buffering |

All four XLRs share two 256-line × 32-byte SRAM banks via `xbox_mfarm` (priority arbitration) and are instantiated and muxed inside `xbox_xfarm`. See [docs/architecture/vit_block_architecture.md](docs/architecture/vit_block_architecture.md) for the full hardware stack description.

---

## Quick start

> First-time setup? See [docs/setup.md](docs/setup.md) before running anything below.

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

### Run the SwiGLU accelerator test

```csh
ddp23_make APP=swiglu_test
```

Expected output:
```
--- SWIGLU TEST START ---
x_in  (Q4.4 raw):   16    8   -8   24    4  -16   12   -4
g_in  (Q4.4 raw):   16   16   16    8    8   16    8   32
Triggering swiglu accelerator...
Accelerator done!
y_out (Q4.4 raw):   14    6   -2   11    1   -2    4   -4
HW cycles (trigger->done): 43
--- SWIGLU TEST FINISH ---
```

### Run an app on the FPGA

With the board programmed (see [FPGA synthesis](docs/fpga_synthesis.md)), from the
Windows `runspace`:

```powershell
ddp23_comp_app  helloworld     # cross-compile
ddp23_load_app  helloworld     # stream over UART
ddp23_execute                  # run + console
```

The full build/run reference (sim + FPGA, every flag, data prep) is
**[docs/build_and_run.md](docs/build_and_run.md)**.

### Adding your own app

1. Create a folder under `src/ips/pulpenix_sw/apps/<your_app>/`
2. Add a `<your_app>.c` source file
3. Run `ddp23_make APP=<your_app>` (sim) — see [docs/apps/](docs/apps/README.md) for existing apps

---

## Documentation

**User guides** (how to use it)
- [First-time setup](docs/setup.md) — environment, toolchain, clone & configure
- [Build & run](docs/build_and_run.md) — the one reference for building/running any app, in sim and on the FPGA, with all flags
- [Apps](docs/apps/README.md) — what every app does, how to run it (sim + FPGA), and its flags; deep-dive: [vit_inference](docs/apps/vit_inference.md)
- [FPGA synthesis & bring-up](docs/fpga_synthesis.md) — synthesize on the Cyclone IV and program the board

**Technical docs** (how it works)
- [ViT block architecture](docs/architecture/vit_block_architecture.md) — forward pass + XBOX hardware stack (mfarm, xfarm, XLR2, XLR3), signal flow, address maps
- [Hardware matmul & attention](docs/architecture/hardware_matmul.md) — the CMD=0x04 streaming matmul sequencer and the on-accelerator attention
- [Roadmap](docs/roadmap.md) — phased development plan and architecture decisions

**Reference**
- [Known issues & gotchas](docs/known_issues.md) — caveats, sharp edges, and "why is it broken" answers
- [ViT-Tiny INT8 accuracy: findings & completion plan](docs/vit_inference_completion_plan.md) — why `vit_inference` scores 0% top-1 today, root cause, and the validated fix
