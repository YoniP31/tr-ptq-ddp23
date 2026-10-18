# Known Issues & Gotchas

Scope: platform caveats. Status: current.

Caveats, sharp edges, and "why is it broken" answers — kept **out** of the user
guides so those stay clean. Organized by area; each entry is *symptom → cause →
fix*. (These could migrate to a bug tracker; for now they live in-repo, versioned
with the code.)

---

## Board bring-up (FPGA)

**Garbage / all wrong after synthesis.**
→ You synthesized but never loaded the bitstream. Run `ddp23_prog_fpga_hir` to
program the `.sof` before running any app.

**`Error (213013): Programming hardware cable not detected` / JTAG chain unreadable.**
→ The board's power switch (next to the power connector) is off, or USB-Blaster
isn't enumerated. Flip the switch on and re-plug the Blaster.

**"Non ASCII" warnings flooding the console during load, or garbled first prints.**
→ Stale power-up boot noise: the core boots empty IMEM and emits junk before the
app is loaded/enabled. It is **not** a baud-rate problem — the baud is 115200 at a
25 MHz oscillator, and trying other bauds still warns. If an app's *first* real
prints are corrupted, add a short startup busy-loop to drain the UART FIFO before
printing (see `trsoc_matmul_test`).

---

## DDR

**All DDR reads return zero.**
→ The `DDR_INTRFC` Verilog macro was not set, so no DDR controller/pins are in the
bitstream. Ensure `set_global_assignment -name VERILOG_MACRO "DDR_INTRFC=1"` is
present/uncommented in the `.qsf` before synthesis. (In sim, pass
`XRUN_FLAGS="+define+DDR_INTRFC"`.)

**DDR addressing bugs.**
→ The streaming matmul helpers require 16-byte-aligned addresses and column counts that are
multiples of 8/16. An off-by-a-tensor address reads the wrong weights and silently degrades the
model; read the first weights back after a load as a sanity check (all zero means a broken load or
address).

---

## Build, submodule & synthesis

**Sim/synth can't find `tr_matmul_ctrl` (or any new `tr_ptq` RTL file).**
→ Two separate things must be current: (a) the `src/ips/tr_ptq` **submodule** must
be at the commit that contains the file — advance it *explicitly* (`git submodule
update` only checks out the pinned commit; it does not move the pointer), and do it
on **both** the Linux sim clone and the Windows synth clone; (b) the file must be
in the source list — `src/ips/xbox/xbox.f` for sim, and the Quartus `.qsf` for
synth.

**Quartus `.qsf` doesn't match `xbox.f`.**
→ The `.qsf` RTL list is **auto-generated** from `xbox.f` by
`fpga/scripts/gen_sources.py` — do not hand-edit it. After adding/removing an RTL
file in `xbox.f`, run `gen_sources.py` (it is *not* invoked by the synthesis
script).

**Unconnected-port / unresolved-module elaboration errors.**
→ Usually the submodule/source-list mismatch above. A genuine new top-level port
(e.g. `clear_acc` on `tr_soc_top_int`) must be wired in every instantiation
(`xbox_xlr_trsoc.sv` and the testbenches).

---

## Firmware & memory

**Linker error: `section .stack ... overlaps section .bss`.**
→ The data memory (~192 KB TCDM) is nearly full. Any sizeable static/`.bss` addition
overflows. Reuse already-allocated large buffers instead of adding new ones; keep test
arrays sized to the largest *actual* case.

**A hardware matmul path gives wrong (but deterministic-per-build) results.**
→ Historically a **stale-done race**: with back-to-back XBOX fires, the `done=0`
clear hadn't landed in SRAM before the poll, so the poll saw the *previous* fire's
`done=1` and read stale results. Fixed by waiting for the clear to be visible
before triggering (in `_mm_fire_block`). Any new tight fire loop must keep that
guard.

---

**DDR image preloaded in simulation reads one line late.**
→ `ddr_lib` issues its load and store commands at address + 16 (pre-increment), so the logical byte address A reads line A/16 + 1 of the `$readmemh` image. `gen_llama_layer.py` puts one zero line at the start of `ddr_sim_mem.hex` to compensate; loads and stores are symmetric, so only preloaded images see it.

**Hang right after the first prints, core spinning at address 0.**
→ The simulation image loads at most about 24 KB of initialized data (`tcdm_bank0.slm` is cut at 6144 words). Larger
`static const` tables are silently dropped, and the next `bm_printf` jumps through an unloaded table to address 0. Keep
embedded test data under about 20 KB (check outputs with a checksum, as `llama_swiglu_test` does) and stream anything
bigger from DDR.

---

## Numerics

**Requantization rounds, it doesn't truncate.**
→ The hardware `requantize_engine_int` computes `Saturate((acc·mult + (1<<(S-1))) >>> S)`
(round-half-up). The software `_quant` was aligned to match. A software reference
that truncates will diverge by ±1 LSB wherever the bias tips a boundary.

Limitations of the Llama configuration (MX variants, the DDR tile buffer, open items) are in
[../llama/hardware-spec.md](../llama/hardware-spec.md#limitations).
