# `fpga/` — FPGA synthesis & board flow (Windows)

This directory is the **Quartus project + board toolkit** for taking `ddp23_pnx`
onto the **Altera Cyclone IV E (EP4CE115F23I7)** board. It used to live in a
separate repo (`ddp23_pnx_fpga_win`); it now lives here so the FPGA build uses the
**same RTL and the same C apps as simulation** — no stale copies.

> Read [`../docs/platform/fpga_synthesis.md`](../docs/platform/fpga_synthesis.md) for the full
> conceptual guide (what gets synthesized, the pre-synth VQM, single-sourcing,
> bring-up). This file is the **Windows command quick-reference**.

The whole flow runs on **Windows**, on the laptop the board is plugged into
(USB-Blaster JTAG + USB-UART). Nothing here runs on the Linux sim server.

---

## Directory contents

| Path | What |
|---|---|
| `gen/` | Quartus project: `fpgnix_hir.qpf/.qsf/.sdc/.cof/.tcl`; compiles run here |
| `src/` | FPGA top wrapper RTL + `vqm_msystem_wrap.vqm` (pre-synth SoC), PLL, RAMs, boot `.mif`s |
| `ddr/` | Altera DDR2 controller IP |
| `utils/` | `run_quartus_hir.bat`, `update_memories.cmd`, `burn_flash.bat`, `prog_fpgnix_fpga_hir.cmd` |
| `docs/` | Quartus install PDF, board/UART/JTAG wiring PDFs, pinout |
| `fpgnix_sw_inc/` | FPGA address-map headers |
| `win_sw_utils/` | `comp_app_pulpv3_opt3.cmd` + `s19to_mif.py` / `s19to_loadh.py` |
| `pyshell/` | Python UART loader + console |
| `scripts/gen_sources.py` | **regenerates the XBOX/tr_ptq file list in `gen/fpgnix_hir.qsf` from `src/ips/xbox/xbox.f`** |
| `setup_win.ps1` | defines the `ddp23_*` PowerShell commands |

The accelerator RTL is **not** copied in here — `gen/fpgnix_hir.qsf` references the
live `../../src/ips/xbox` and `../../src/ips/tr_ptq`. The C apps and SW libs are
likewise compiled straight from `../../src/ips/pulpenix_sw`.

---

## One-time Windows setup

Expected working-root layout on the laptop (siblings, no spaces/Hebrew in path):

```
<work-root>\
├── toolchain\pulp-gcc-win64-20200913\bin\     <- extract the GCC zip here
├── runspace\loads\                            <- build artifacts land here; run cmds from runspace\
└── ddp23_pnx\                                  <- git clone of this repo
    └── fpga\   (this directory)
```

1. **Quartus Prime 21.1 Lite** — see `docs/DDP23_FPGA_install_quartus_v21_win11.pdf`.
   Put `...\quartus\bin64` on the Windows `PATH` (test: `quartus_cmd.exe`).
2. **Git for Windows**, **Python 3** (Anaconda recommended) + `pip install pyserial`.
3. **Windows GCC toolchain:** download `pulp-gcc-win64-20200913.zip` and extract so
   `<work-root>\toolchain\pulp-gcc-win64-20200913\bin` exists.
4. Create `<work-root>\runspace\loads\`.
5. If PowerShell blocks scripts: run once as admin `Set-ExecutionPolicy Unrestricted -Force`.

---

## Compile the FPGA bitstream (after any XBOX RTL change)

If you added/renamed/removed accelerator source files, first **regenerate the qsf
file list** from `src/ips/xbox/xbox.f` (single source of truth):

```powershell
# from fpga\gen
python ..\scripts\gen_sources.py
```

Then run the hierarchical compile:

```powershell
# from fpga\gen
..\setup_win.ps1          # if not already sourced in this terminal
..\utils\run_quartus_hir.bat
```

Outputs land in `fpga\gen\output_files\` (`fpgnix_hir.sof` / `.jic` / `.svf`).
Check `map.log`, `fit.log`. FIT should take ~15 min; seconds means it failed.

> SoC/core (non-XBOX) changes need a regenerated `vqm_msystem_wrap.vqm` — see
> `../docs/platform/fpga_synthesis.md` §"The VQM". XBOX-only changes do **not**.

## Program the board & run an app

```powershell
# from <work-root>\runspace
..\ddp23_pnx\fpga\setup_win.ps1     # once per terminal; defines ddp23_* commands

ddp23_prog_fpga_hir                  # load .sof over USB-Blaster JTAG
ddp23_clx_app  vit_inference         # compile + load + execute (UART console)
```

Individual steps: `ddp23_comp_app <app>`, `ddp23_load_app <app>`, `ddp23_execute`,
`ddp23_lx_app <app>` (load+exec). Apps are taken from
`..\ddp23_pnx\src\ips\pulpenix_sw\apps\<app>`.

Bake an app into the bitstream: `..\utils\update_memories.cmd <app>` (from `gen\`).
Burn to flash: `..\utils\burn_flash.bat`. `PIN_T1` is the manual hardware reset.