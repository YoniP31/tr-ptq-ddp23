# Known Issues & Gotchas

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

**Weight load takes ~15–20 min over UART.**
→ Expected for the full 5.69 MB blob at 115200 baud. The residency sentinel caches
it in DDR across resets, so subsequent runs skip the load. A 1-byte-per-line hex
format used to force a per-byte read-modify-write (24 h!); the current 16-byte/line
format uses the fast word path.

**DDR addressing bugs (`vit_inference`).**
→ The DDR layout (`tools/data/weight_layout.h`) uses byte offsets; the streaming
matmul helpers require 16-byte-aligned addresses and column counts that are
multiples of 8/16. Off-by-a-tensor bugs read the wrong weights and silently
degrade the model — the firmware reads `W_Q[0]` back after load as a sanity check
(all-zero ⇒ broken load/addressing).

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
→ The data memory (~192 KB TCDM) is nearly full with the ViT-Tiny buffers. Any
sizeable static/`.bss` addition overflows. Reuse the already-allocated large
buffers (e.g. `K_buf`/`V_buf`/`X_norm` are dead by Phase 3) instead of adding new
ones; keep test arrays sized to the largest *actual* case.

**A hardware matmul path gives wrong (but deterministic-per-build) results.**
→ Historically a **stale-done race**: with back-to-back XBOX fires, the `done=0`
clear hadn't landed in SRAM before the poll, so the poll saw the *previous* fire's
`done=1` and read stale results. Fixed by waiting for the clear to be visible
before triggering (in `_mm_fire_block`). Any new tight fire loop must keep that
guard.

---

## Numerics & model accuracy

**Requantization rounds, it doesn't truncate.**
→ The hardware `requantize_engine_int` computes `Saturate((acc·mult + (1<<(S-1))) >>> S)`
(round-half-up). The software `_quant` was aligned to match. A software reference
that truncates will diverge by ±1 LSB wherever the bias tips a boundary.

**The encoder is a near-no-op / the class barely responds to the input.**
→ The hardware RMSNorm has a **valid input range**: per-8-group Σx² must be roughly
above ~3000, or `rmsnorm_hw` collapses toward 0, zeroing Q/K/V. The calibrated
activation scales (and the zero-placeholder / low-contrast inputs) produce Σx² well
below that, so the encoder collapses. This is a **calibration/scale limitation, not
a datapath bug** — the patch embedding is bit-exact to the host reference.

**The INT8 class doesn't match the float model.**
→ Per-tensor INT8 quantization plus saturating INT8 residual adds are lossy;
activations saturate over 12 layers and the classifier is only weakly
input-sensitive. Improving this is a calibration task (per-channel scales,
activation/residual rescaling), independent of the hardware — which faithfully
executes whatever INT8 model it is given.

**The full-inference class is not a meaningful classification (yet).**
→ The FPGA full-run input path streams a real image now, but combined with the two
points above the result is input-dependent but not accurate. Treat it as a
functional/datapath demonstration until the calibration work lands.


## Llama VPU changes (branch `llama-research`)

**Firmware that issues RMSNorm CMD=0x03 no longer works on this branch.**
→ Single-tile RMSNorm (CMD=0x03) was replaced by the tiled flow (cmds 0x07/0x08/0x09/0x0A, `RMS_LOG2N` register), because the
Llama-width RMSNorm (2048 elements) needs a programmable mean shift and a wide `inv_rms`. The ViT-Tiny library
`src/ips/pulpenix_sw/apps/libs/tr_tensor_lib/tr_tensor.c` (`tr_rmsnorm`, `tr_matmul_rmsnorm` → `CMD_RMSNORM`) still issues 0x03:
the controller ignores it and the xbox waits for a result that never comes. The ISCAS snapshot branch (`ISCAS-20261013`,
submodule pinned to the tagged RTL) keeps the old behaviour. Options: port the firmware to the new sequence (log2N = 3, one tile:
0x07, 0x09, 0x0A) or add a compatibility command 0x03 that runs it.

**The 12-bit `inv_rms` cap.**
→ RMSNorm's growth-branch `inv_rms` is capped at 4095 (register width). It is unreachable for per-token-quantized rows
(max|x| = 127 gives a mean-square of at least 127²/N), but rows with a much smaller max can differ from an uncapped model.
`rms_inv_cap` in `tools/models/vpu_ops.py` mirrors it.

**The FALLBACK configuration is software-only and breaks GELU at saturation.**
→ The 1-segment ln (c=6, B=5) has an intercept of 3/64, so `ln(1)` comes out as 1 LSB instead of 0 and sigma(x) at large x is
off by up to 8 LSB for GELU. It is not in the RTL (the ln unit supports it parametrically, the rest does not).

**Two builds: no-GELU (default) and GELU.**
→ `GELU_EN` (default 0; macro `GELU_ENABLE` sets 1) is a compile-time switch through `tr_soc_top_int`, `tr_soc_ctrl_int`, `tr_nonlinear_vpu` and `tr_backbone_wrapper`. The default no-GELU (Llama) build drops `alpha_stabilizer`, `symmetry_modifier`, `pre_ln_modifier`, the ln unit and post-ln logic on lanes 1..7, `scratch_b`, the GELU controls and the GELU-only vec-mul cast modes. Command 2 (GELU) does nothing in that build, so ViT-style firmware (`tr_tensor.c`, which also uses GELU) needs `GELU_ENABLE`. The GELU testbench filelists (`tr_gelu_int`, `tr_gelu_fused_int`, `tr_soc_top_int`, `tr_nonlinear_vpu` and the GELU energy pilot) already add `+define+GELU_ENABLE`; other flows can pass it with `RTL_DEFINES=GELU_ENABLE python3 ../verification/verify_block.py <block>`. For Genus add `-define GELU_ENABLE` to `read_hdl`, or elaborate with `-parameters {{GELU_EN 1}}`. Synthesis scripts that pass nothing now build the no-GELU design.

**MX variants (`tr_soc_top_mx`, `tr_soc_ctrl_mx`) are not updated** for the new ports, commands and registers.

**`softmax_baseline` (`rtl_baseline/tr_softmax.sv`) shows a max error of 13 against its model** — it already did before the Llama changes.
