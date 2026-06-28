# FPGA Synthesis & Bring-up Guide

How to take the `ddp23_pnx` design from simulation to a running bitstream on the
physical FPGA. The FPGA flow now lives **inside this repo** under
[`fpga/`](../fpga/) — it is no longer a separate `ddp23_pnx_fpga_win` clone. This
document explains how that integration is organized, what gets synthesized, and the
full synthesize → program → run flow.

> **Target board:** Altera/Intel **Cyclone IV E — EP4CE115F23I7** (Quartus Prime
> 21.1 Lite). The SoC reaches the host over **USB-Blaster JTAG** (bitstream
> programming) and **USB-UART @ 115200** (software load + console).
>
> **The FPGA side is Windows-only.** Synthesis (Quartus), programming
> (USB-Blaster), and the UART loader all run on the Windows laptop the board is
> attached to. Simulation stays on the Linux lab/cloud server. The two share one
> git repo and one set of RTL/app sources.

---

## 1. How the FPGA flow is integrated

Previously the FPGA project was a **separate repository** that carried its own —
and perpetually **stale** — copy of the accelerator RTL and apps. Every synthesis
began with an error-prone manual copy from the simulation repo. That copy step is
now gone: the Quartus project sits in [`fpga/`](../fpga/) and points directly at
this repo's live sources.

```
ddp23_pnx/
├── src/ips/xbox/            # accelerator RTL  ─┐ single source of truth,
├── src/ips/tr_ptq/          # accelerator RTL  ─┤ used by BOTH sim and FPGA
├── src/ips/pulpenix_sw/     # C apps + SW libs ─┘
└── fpga/                    # ← the FPGA project + Windows board toolkit
    ├── gen/                 # Quartus project (.qpf/.qsf/.sdc/.cof/.tcl); compiles run here
    ├── src/                 # FPGA top wrapper + vqm_msystem_wrap.vqm + PLL/RAMs/boot .mif
    ├── ddr/                 # Altera DDR2 controller IP
    ├── utils/               # run_quartus_hir.bat, update_memories.cmd, burn_flash.bat, prog_*.cmd
    ├── docs/                # Quartus install PDF, board/UART/JTAG wiring PDFs
    ├── fpgnix_sw_inc/       # FPGA address-map headers
    ├── win_sw_utils/        # comp_app_pulpv3_opt3.cmd + s19to_mif.py / s19to_loadh.py
    ├── pyshell/             # Python UART loader + console
    ├── scripts/gen_sources.py   # regenerates the qsf source list from src/ips/xbox/xbox.f
    └── setup_win.ps1        # defines the ddp23_* PowerShell commands
```

**No RTL or app duplication.** `fpga/gen/fpgnix_hir.qsf` references the accelerator
RTL via relative paths into `../../src/ips/xbox` and `../../src/ips/tr_ptq`, and the
SW build (`comp_app_pulpv3_opt3.cmd`) compiles apps + libs directly from
`../../src/ips/pulpenix_sw`. Editing RTL or an app updates **both** simulation and
FPGA automatically.

### The qsf source list is generated, not hand-maintained
[`src/ips/xbox/xbox.f`](../src/ips/xbox/xbox.f) is the authoritative accelerator
file list (the simulator already uses it). [`fpga/scripts/gen_sources.py`](../fpga/scripts/gen_sources.py)
parses it and rewrites the block between these markers in the qsf:

```
# >>> XBOX/tr_ptq SOURCES (generated ...)
   ... set_global_assignment -name SYSTEMVERILOG_FILE ../../src/ips/... (x31)
# <<< XBOX/tr_ptq SOURCES
```

So when you add/rename/remove accelerator RTL, edit `xbox.f`, re-run
`python ..\scripts\gen_sources.py` from `fpga\gen`, and the synthesis file set
stays in lock-step with simulation. (The non-accelerator files — top wrapper, PLL,
RAMs, DDR IP, VQM — are listed statically in the qsf and rarely change.)

---

## 2. What actually gets synthesized — and the VQM

The Quartus project does **not** re-synthesize the RISC-V core / SoC. The core is
delivered as a pre-synthesized hierarchical netlist **`fpga/src/vqm_msystem_wrap.vqm`**,
instantiated by the `fpgnix_hir` top level. Quartus synthesizes only:

- the FPGA top wrapper (`fpgnix_hir.sv`, `fpgnix_gpp.sv`, APB fabric, PLL, RAMs), and
- **your XBOX accelerator** — the files in the generated qsf block, i.e.
  `xbox_xlr_swiglu` (XLR1), `xbox_xlr_trsoc` (XLR2), `xbox_xlr_dma` (XLR3), the
  `xbox`/`xfarm`/`mfarm` fabric, and the whole `tr_ptq` RTL tree they depend on.

Implications:
- **XBOX-only changes do NOT need a new VQM** — regenerate the qsf (if files
  changed) and re-run the Quartus compile. This is the common case.
- Changing the **core/SoC** (CPU, memories, peripherals) *does* require
  regenerating the VQM. That path needs **Synplify** to work around Quartus
  elaboration limits and is documented in
  `src/ips/pulpenix/src/fpga/vqm_hir_fpga_syn_guide.txt`. You should not need it for
  ViT bring-up — the accelerator is entirely in XBOX.

This is why the heavy/fixed part (the core) is a frozen netlist while the part you
iterate on (XBOX) is small and fast to recompile.

---

## 3. End-to-end flow (Windows, board attached)

### Working-root layout on the laptop
```
<work-root>\
├── toolchain\pulp-gcc-win64-20200913\bin\
├── runspace\loads\          <- run commands from here; build artifacts land here
└── ddp23_pnx\               <- git clone of this repo (contains fpga\)
```
One-time prerequisites (Quartus 21.1, Git, Python+pyserial, the Windows GCC
toolchain, PATH/exec-policy) are in [`fpga/README.md`](../fpga/README.md) and
`fpga/docs/DDP23_FPGA_install_quartus_v21_win11.pdf`.

### Step 1 — (if accelerator files changed) regenerate the qsf list
```powershell
# from ddp23_pnx\fpga\gen
python ..\scripts\gen_sources.py
```

### Step 2 — synthesize (hierarchical compile)
```powershell
# from ddp23_pnx\fpga\gen
..\setup_win.ps1
..\utils\run_quartus_hir.bat
```
Runs `quartus_map` → `quartus_fit` → `quartus_asm` → `quartus_cpf` (emits `.svf`
and `.jic`). Gate checks:
- **Synthesizability:** resolve every error in `map.log`. (GUI alt: open
  `fpga/gen/fpgnix_hir.qpf`, run only *Analysis & Synthesis*.)
- **Fit ≈ 15 min.** Seconds = it failed; read `fit.log`.
- **Timing:** check the fit timing summary against the PLL clock in
  `fpgnix_hir.sdc`. The deepest XLR2 paths (the `tr_backbone` exp/ln pipeline) are
  the likely critical paths (roadmap §6c).
- Output bitstream: `fpga/gen/output_files/fpgnix_hir.sof` (verify timestamp).

### Step 3 — program the FPGA (JTAG)
```powershell
# from <work-root>\runspace
..\ddp23_pnx\fpga\setup_win.ps1
ddp23_prog_fpga_hir          # loads .sof over USB-Blaster (volatile)
```
Programming asserts hardware reset automatically; `PIN_T1` is the manual reset.
For a **non-volatile** boot, burn the `.jic` to flash with `..\ddp23_pnx\fpga\utils\burn_flash.bat`.

### Step 4 — compile, load, and run your app
```powershell
# from <work-root>\runspace
ddp23_comp_app  vit_inference          # gcc -O3 -march=rv32imxpulpv3 → .mif/.s19/loadh
ddp23_load_app  vit_inference          # push over UART
ddp23_execute                          # run + console
# one-shots:
ddp23_lx_app    vit_inference          # load + execute
ddp23_clx_app   vit_inference          # compile + load + execute
```
`comp_app_pulpv3_opt3.cmd` builds with `-DFPGNIX -DFPGA_EMUL` and links the
`sys_lib`/`ddr_lib`/`iosim_lib`/`bm_printf_lib` libraries and `crt0` **from this
repo's `src/ips/pulpenix_sw`**, then `s19to_mif.py` / `s19to_loadh.py` convert the
ELF to memory images in `runspace\loads\`.

### (Optional) bake an app into the bitstream
```powershell
# from ddp23_pnx\fpga\gen
..\utils\update_memories.cmd vit_inference   # swaps boot .mif, re-emits .sof/.jic
```
so the board runs your app straight out of reset (no UART load needed).

---

## 4. Running this while temporarily on the Linux server

The FPGA side is Windows/board-bound by design, so there is nothing to run on the
Linux server for synthesis or bring-up. What you can usefully do from Linux *now*,
before you have the board:

- **Keep simulating** — the sim result is the golden reference you diff against
  on-board (`vit_block_test` / `vit_inference`).
- **Keep `xbox.f` complete and correct.** Because the qsf list is generated from
  it, an accurate `xbox.f` means the Windows side is a clean
  `gen_sources.py` + compile with no manual fixups.

When you move to the Windows laptop: clone this repo into `<work-root>\ddp23_pnx`,
create `runspace\loads\` and `toolchain\…`, then follow §3.

---

## 5. Bring-up checklist

- [ ] Windows prereqs installed (Quartus 21.1, Git, Python+pyserial, `pulp-gcc-win64`).
- [ ] `xbox.f` lists exactly the accelerator RTL you intend to synthesize.
- [ ] `python ..\scripts\gen_sources.py` → qsf source block regenerated.
- [ ] `..\utils\run_quartus_hir.bat` → `map.log` clean → `fit` ≈ 15 min, timing
      closes → `fpgnix_hir.sof` regenerated.
- [ ] `ddp23_prog_fpga_hir` → `ddp23_clx_app <app>` → diff UART console output
      against the simulation golden.
- [ ] Record clock frequency, LUT/DSP/BRAM utilization, and per-op cycle counts
      (roadmap §6c).