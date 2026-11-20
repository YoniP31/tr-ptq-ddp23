# FPGA Synthesis & Bring-up

Scope: Quartus synthesis and board bring-up on the Cyclone IV (not the 65 nm ASIC flow, which lives in the TR-PTQ synthesis branch). Status: current.

Take the design from RTL to a running bitstream on the board.

> **Board:** Cyclone IV E — EP4CE115F23I7, Quartus Prime 21.1 Lite.
> **Host link:** USB-Blaster JTAG (program) + USB-UART @ 115200 (load + console).
> **Windows only** — synthesis, programming, and the UART loader run on the
> Windows laptop the board is attached to. Simulation stays on Linux; both share
> this one repo.

The Quartus project lives in [`fpga/`](../../fpga/) and references the live RTL/app
sources directly (`../../src/ips/…`) — editing RTL or an app updates sim **and**
FPGA. One-time Windows prerequisites (Quartus, Git, Python+pyserial, the Windows
GCC toolchain) are in [`fpga/README.md`](../../fpga/README.md).

---

## Laptop layout

```
<work-root>\
├── toolchain\pulp-gcc-win64-20200913\bin\
├── runspace\loads\        <- run app commands from here
└── ddp23_pnx\             <- this repo (contains fpga\)
```

Before any command, activate the PowerShell commands once per shell:

```powershell
# from <work-root>
.\ddp23_pnx\fpga\setup_win.ps1
```

---

## Flow

### 1. Regenerate the source list — only if accelerator RTL changed
The Quartus `.qsf` RTL list is generated from [`src/ips/xbox/xbox.f`](../../src/ips/xbox/xbox.f)
(the same file the simulator uses). After adding/removing an RTL file in `xbox.f`:

```powershell
# from ddp23_pnx\fpga\gen
python ..\scripts\gen_sources.py
```

### 2. Synthesize

```powershell
# from ddp23_pnx\fpga\gen
..\utils\run_quartus_hir.bat
```

Runs map → fit → asm → cpf. Checks:
- `map.log` must be error-free.
- Fit takes ~15 min (seconds ⇒ it failed — read `fit.log`).
- Timing: compare the fit summary against the PLL clock in `fpgnix_hir.sdc`.
- Output: `fpga/gen/output_files/fpgnix_hir.sof` (check the timestamp).

> Only the FPGA top wrapper + the **XBOX accelerator** are synthesized. The RISC-V
> core is a frozen netlist (`fpga/src/vqm_msystem_wrap.vqm`), so XBOX-only changes
> never need a new VQM — just steps 1–2. Regenerating the VQM (core/SoC changes)
> needs Synplify and is out of scope for accelerator work.

### 2b. Power and results (optional)

After a fit, `quartus_pow <revision>` (run in the project folder; or Processing > Start > Start PowerPlay Power Analyzer) writes `<revision>.pow.rpt` and `.pow.summary`.
Without an activity file the estimate is vectorless (default 12.5% toggle rate, confidence Low); only the core dynamic figure belongs to the design (core static is device leakage).
The power clock comes from the SDC: for `fpgnix` the PLL clock `clk10` (10 MHz), for the standalone VPU the `create_clock` period in `tr_nonlinear_vpu_standalone.sdc`.
Fmax: TimeQuest, Multicorner Timing Analysis Summary, worst (Slow 1200mV 100C) corner. Results of the latest fits: [synthesis-results](../llama/synthesis-results.md#fpga-fit-cyclone-iv-e).

### 3. Program the board

```powershell
# from <work-root>\runspace
ddp23_prog_fpga_hir          # loads the .sof over USB-Blaster (volatile)
```

Programming asserts reset; `PIN_T1` is the manual reset. For a non-volatile boot,
burn the `.jic`: `..\ddp23_pnx\fpga\utils\burn_flash.bat`.

### 4. Compile, load, run an app

```powershell
# from <work-root>\runspace
ddp23_comp_app  trsoc_matmul_test
ddp23_load_app  trsoc_matmul_test
ddp23_execute
# shortcuts:
ddp23_lx_app    trsoc_matmul_test     # load + execute
ddp23_clx_app   trsoc_matmul_test     # compile + load + execute
```

App C defines go through `$env:APP_CDEFINES` before `ddp23_comp_app` (see
[build_and_run.md](build_and_run.md)).

### (Optional) bake an app into the bitstream

```powershell
# from ddp23_pnx\fpga\gen
..\utils\update_memories.cmd trsoc_matmul_test    # swaps boot .mif, re-emits .sof/.jic
```

so the board runs the app straight out of reset (no UART load).

---

## Checklist

- [ ] `.\ddp23_pnx\fpga\setup_win.ps1` sourced.
- [ ] (if RTL changed) `gen_sources.py` → `.qsf` regenerated.
- [ ] `run_quartus_hir.bat` → `map.log` clean, fit ~15 min, timing closes, fresh `.sof`.
- [ ] `ddp23_prog_fpga_hir` → `ddp23_clx_app <app>` → console output matches the sim golden.

Stuck (no cable, gibberish, DDR all-zero, submodule mismatch)? See
[known_issues.md](known_issues.md).
