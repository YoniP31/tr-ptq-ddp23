# Standalone `tr_nonlinear_vpu` FPGA fit (M2)

Fits `tr_nonlinear_vpu` alone — not through the XBOX/pulpenix SoC in `../gen/` —
to get its true Fmax free of the host-clock ceiling. Same device/tool as the
existing SoC fit (Cyclone IV E EP4CE115F23I7, Quartus Prime 21.1 Lite),
Windows only (this repo is shared between Linux sim and Windows FPGA, same as
the main [`fpga_synthesis.md`](../../docs/platform/fpga_synthesis.md) flow).

## Run it

1. Open Quartus Prime 21.1 Lite.
2. **File > Open Project** → `fpga/tr_nonlinear_vpu_standalone/tr_nonlinear_vpu_standalone.qpf`.
3. **Processing > Start Compilation.** This runs Analysis & Synthesis → Fitter →
   Assembler → TimeQuest Timing Analysis in one pass (no separate step needed).
   - If it errors out during Analysis & Synthesis, that's most likely a
     SystemVerilog construct Quartus's native synthesis doesn't like (this RTL
     has only ever been run through Xcelium/Genus before). Send me the exact
     error from the message log — don't try to work around it yourself, since
     the fix might need to touch shared RTL.
4. When compilation finishes, pull three things from **Processing > Compilation
   Report**:

   **a. Resource counts** — the top-level **Fitter > Fitter Summary** page:
   Total logic elements, Total registers, Embedded Multiplier 9-bit elements,
   Total memory bits / M9K blocks used.

   **b. Fmax, all corners** — **TimeQuest Timing Analyzer > Multicorner Timing
   Analysis Summary**. It's a small table, one row per corner (e.g. "Slow
   1200mV 85C", "Slow 1200mV 0C", "Fast 1200mV 0C" — the exact corner names
   Quartus lists depend on this part's speed grade, so just copy the whole
   table as-is). The number we want is the **Restricted Fmax on the slowest,
   hottest corner** — worst-case, not the fastest one.

   **c. Critical path** — still in TimeQuest, open the **Slow Model > Setup:
   'clk'** report for that same worst corner and look at the single worst
   (least-slack) path. Copy the source and destination register's full
   hierarchical names from that panel (e.g. `u_backbone|u_exp[3]|...`) — one
   or two lines is enough, I don't need the whole path table.

5. Send me (a), (b), and (c). I'll turn (b) into the throughput numbers
   (cycles from Table II ÷ Fmax, at N=8) and (c) into the one-line
   "what's actually limiting this" note — no further Quartus runs needed on
   your end unless the numbers look off and we need to dig in.

## What's in this project

- `tr_nonlinear_vpu_standalone.qsf` — device/top-level/RTL-file-list/virtual-pin
  setup. RTL list mirrors `tb_soc/tr_nonlinear_vpu/tr_nonlinear_vpu.f` exactly
  (the already-simulated dependency set); if that `.f` file ever changes,
  this list needs the same edit.
- `tr_nonlinear_vpu_standalone.sdc` — a single tight clock constraint
  (150 MHz) on `clk`. It's deliberately tighter than we expect to close —
  don't worry if it fails; the real number comes from the Fmax Summary in
  step 4b above, not from whether this specific constraint passed.
- Every top-level port is a virtual pin (`VIRTUAL_PIN ON` wildcard in the
  `.qsf`), so pin count/placement can't limit the fit — only internal
  register-to-register timing is being measured, same convention as this
  design's ASIC (Genus) reg2reg characterization.
- `MX_MODE` is intentionally left undefined, matching how the real INT-datapath
  SoC (`tr_soc_top_int.sv`) already instantiates this module.
