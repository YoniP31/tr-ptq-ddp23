# `vit_inference` — ViT-Tiny INT8 inference on PULPenix / XBOX

End-to-end firmware that runs **ViT-Tiny** image classification in INT8 on the
PULPenix RISC-V core with the XBOX accelerator, streaming all weights from DDR.

App source: [`src/ips/pulpenix_sw/apps/vit_inference/vit_inference.c`](../src/ips/pulpenix_sw/apps/vit_inference/vit_inference.c)
Tensor library: [`src/ips/pulpenix_sw/apps/libs/tr_tensor_lib/tr_tensor.c`](../src/ips/pulpenix_sw/apps/libs/tr_tensor_lib/tr_tensor.c)

Model dimensions (from [`tools/data/scales.h`](../tools/data/scales.h)): 12 layers,
seq 197 (196 patches + CLS), dim 192, 3 heads × head_dim 64, FFN 768, 1000 classes.

---

## 1. Pipeline

```
  raw image ─▶ patch embed ─▶ +CLS ─▶ +pos ─▶ 12 × encoder block ─▶ class head ─▶ argmax
              (W_patch)        (cls)   (pos)    (tr_vit_block_ddr)     (W_head)
```

Each **encoder block** is `tr_vit_block_ddr()`, pre-norm, run in three phases to
fit the 192 KB TCDM while streaming weights from DDR:

| Phase | Work | Weights streamed |
|-------|------|------------------|
| 1 | RMSNorm → `X_norm`; compute K, V for **all** tokens | `W_K`, `W_V` (once each) |
| 2 | Per token: Q projection, flash attention (per head), output projection + residual | `W_Q`, `W_O` |
| 3 | Per token: RMSNorm, FFN (GELU gate + down) + residual | `W_gate`, `W_down` |

Weights are loaded `TR_M=4` rows at a time into a single shared tile buffer
(`_ddr_tile_buf`), so a full weight matrix never resides in TCDM at once.

---

## 2. Weight preparation

All weights live in DDR. The host-side pipeline:

```
export_vit_tiny.py     # PyTorch ckpt → tools/data/vit_tiny/weights_int8/*.npy
calibrate_vit_tiny.py  # → tools/data/scales.h   (per-layer mult/shift)
pack_weights.py        # *.npy → tools/data/vit_tiny/weights.bin + tools/data/weight_layout.h
gen_ddr_sim_mem.py     # weights.bin → apps/vit_inference/ddr_sim_mem.hex   (sim DDR image)
```

One-shot helper (assumes export + calibration already done; `--full` re-runs them):

```bash
tools/scripts/vit_tiny/prepare_vit_weights.sh          # pack + gen DDR image
tools/scripts/vit_tiny/prepare_vit_weights.sh --full   # export + calibrate + pack + gen
```

`weight_layout.h` provides DDR byte-address macros: `DDR_ADDR_W_Q(i)`,
`DDR_ADDR_W_K(i)`, …, `DDR_ADDR_W_PATCH`, `DDR_ADDR_W_HEAD`, `DDR_ADDR_CLS_TOKEN`,
`DDR_ADDR_POS_EMBED`. Tensors are 16-byte aligned; all ViT-Tiny sizes are already
multiples of 16, so no padding is needed.

### DDR addressing model (important — this caused real bugs)

`ddr_lib`'s `load_from_ddr(A, …)` **pre-increments the address by 16** before the
first 128-bit burst, so a load of byte address `A` actually returns the DDR word
at `A + 16`. `store_to_ddr()` has the identical pre-increment, so on FPGA the two
cancel (round-trip is correct).

For the simulation preload, two things must line up with this:

1. **`gen_ddr_sim_mem.py` prepends one dummy 16-byte line** so weight word *i*
   lands at `mem[i+1]` — matching what `store_to_ddr` would have written. Without
   it, every weight reads one line early.
2. **The PSD DDR sim model indexes `mem` by word number** (`mem[local_address >> 4]`,
   see [`sim_psd_ddr_intrfc.v`](../src/ips/ddr/src/sim_psd_ddr_intrfc.v)). The raw
   `local_address` is a *byte* address; without the `>> 4`, high addresses (the
   layer weights) map past the loaded region and read back as zero.

The sim model also **zero-initialises** its memory before `$readmemh`, so an
out-of-range read returns `0` instead of `X` (prevents the "branch decision is X"
crash). The trade-off: a bad address fails *silently* as zeros rather than loudly
as X — which is why the firmware does a startup **weight sanity check** (reads
`W_Q[0]` and aborts if all-zero).

---

## 3. Build & run (simulation)

Run from the sim directory (`ddp23_pulpenix/sim/`). `ddp23_make` is the alias from
`nx_setup.sh` (`qrun -i make -f .../sim.make BAUD_RATE=2500000`).

```tcsh
cd ~/ws/ddp23_pulpenix/sim
ddp23_make APP=vit_inference \
  XRUN_FLAGS="+define+DDR_INTRFC+PSD_DDR+SIM_PRELOAD_DDR" \
  TIMEOUT=50000000000
```

Quick-test mode is **on by default** (see §4), so no `CDEFINES` is needed for a
fast functional run. Make sure `ddr_sim_mem.hex` exists in the app dir first
(`prepare_vit_weights.sh`).

### Flag reference

| Flag | Vehicle | Reaches | Purpose |
|------|---------|---------|---------|
| `+define+DDR_INTRFC` | `XRUN_FLAGS` | RTL | Enable the DDR interface hardware |
| `+define+PSD_DDR` | `XRUN_FLAGS` | RTL | Use the fast behavioral DDR model (not the slow Altera one) |
| `+define+SIM_PRELOAD_DDR` | `XRUN_FLAGS` | RTL | `$readmemh` the weight image into DDR at time 0 |
| `+define+XBOX_APB_VERBOSE` | `XRUN_FLAGS` | RTL | Re-enable the GPP/XBOX `$display` traffic (off by default) |
| `TIMEOUT=<ns>` | make var | TB | Sim timeout; quick-test needs ~5e10 |
| `CDEFINES="-D…"` | make var | **app only** (`test.o`) | Firmware defines for `vit_inference.c` |
| `INCDIR="-D…"` | make var | **app + libs** | Firmware defines that must also reach `tr_tensor.c` |

> `CDEFINES` only reaches the app translation unit. Defines needed inside the
> tensor **library** (e.g. `TR_VIT_DEBUG`) must go through `INCDIR`.

### Firmware build defines (`vit_inference.c`)

All are optional `-Dxxx` firmware defines. **Defaults are auto-selected per
target** so a plain build works on both FPGA and RTL sim — override only for
non-default behaviour. `FPGA_EMUL` is set by the FPGA compile script
(`comp_app_*.cmd`), never by hand, and is how the app tells the two targets
apart. The consolidated block at the top of `vit_inference.c` is the source of
truth; this table mirrors it.

| Define | Default | Effect |
|--------|---------|--------|
| `VIT_FULL_RUN` | **on for FPGA** | Full model: 196 patches, 12 blocks, seq 197, 1000 classes |
| `SIM_QUICK_TEST` | **on for sim** | 1 patch, 1 block, seq 4, 4 classes + synthetic activations (guards against an accidental multi-hour RTL run) |
| `DDR_UART_LOAD` | **on for FPGA** | Stream `weights_hex.txt` into DDR over the pyshell UART link |
| `DDR_HOST_PRELOAD` | off | A host script pre-loads DDR; skip the UART transfer |
| `DDR_LOAD_BYTES=N` | auto | Bytes streamed to DDR — quick-test loads layer 0 only (~820 KB), full run loads all 5.69 MB. Baked into the residency sentinel, so a size change forces a fresh reload |
| `SIM_NO_SYNTH_ACTIVATIONS` | off | Use real embeddings instead of the quick-test synthetic activations |
| `TR_VIT_DEBUG` | off | Per-stage block prints (in `tr_tensor.c`; pass via `INCDIR`) |

Run mode is auto-selected only when **neither** `VIT_FULL_RUN` nor
`SIM_QUICK_TEST` is set; setting one explicitly wins. `DDR_UART_LOAD` and
`DDR_LOAD_BYTES` then follow from the target and run mode.

Full run in RTL sim (correct but very slow — this is what the FPGA does by
default):

```tcsh
ddp23_make APP=vit_inference CDEFINES="-DVIT_FULL_RUN" \
  XRUN_FLAGS="+define+DDR_INTRFC+PSD_DDR+SIM_PRELOAD_DDR" TIMEOUT=...
```

On the **FPGA**, no defines are needed — `ddp23_comp_app vit_inference` builds
the full model with UART weight load automatically (see `docs/fpga_synthesis.md`
for the program/load/run flow). To instead run the fast quick-test on FPGA, add
`-DSIM_QUICK_TEST` to the app compile in `comp_app_pulpv3_opt3.cmd`.

---

## 4. Quick-test mode & synthetic activations

`SIM_QUICK_TEST` shrinks the run to one patch / one block / seq 4 / 4 classes so a
full pipeline pass finishes quickly in RTL.

It also **injects synthetic activations** in `[-64, 64]` before the encoder
blocks. This is required because the hardware RMSNorm only produces valid output
when **Σx² > ~3000 per 8-element group**. Real activations here are small (zero
placeholder image + small pos/cls), so RMSNorm would collapse to ~0 and the block
would be a no-op. Synthetic values (Σx² ≈ 10900/group) exercise the real
attention/FFN datapath against the DDR-streamed weights.

This mode is for **datapath verification, not accuracy**. A correct run shows
`[BLOCK 0] x[0][:4]` *differing* from the injected input, with self-consistent
residual arithmetic (`x += O-proj; x += ffn_out`).

---

## 5. Memory budget (TCDM = 192 KB)

| Buffer | Size | Where |
|--------|------|-------|
| `x` (activations) | 197 × 192 = 37 824 B | `vit_inference.c` global |
| `K_buf`, `V_buf`, `X_norm` | 3 × 37 824 = 113 472 B | `tr_vit_block_ddr` statics |
| `K_h`, `V_h_T` | 2 × 12 608 = 25 216 B | statics |
| `_ddr_tile_buf` | 3 072 B | shared weight tile |
| `scores`, `head_out`, … | ~5 KB | misc |
| **Stack** | 8 KB | top of TCDM |

Total ≈ 185 KB of the 192 KB — packed tight. Adding large statics or format
strings can tip `.bss` into the stack region (a hard link error); keep debug
prints behind `TR_VIT_DEBUG`.

---

## 6. FPGA bring-up

The same firmware binary runs on FPGA. Differences vs. simulation:

- **No `PSD_DDR` / `SIM_PRELOAD_DDR`** — the behavioral model and `$readmemh` are
  sim-only. On FPGA the real DDR controller is used; preload `weights.bin` into
  DDR via the boot loader / host, or build with `-DDDR_UART_LOAD` to stream it
  over pyshell at startup.
- **Build with `-DVIT_FULL_RUN`** for the real model, and supply a real image
  (replace the zero-patch placeholder in Step 2/3).
- **`init_ddr()` waits for real calibration** (returns immediately under `PSD_DDR`).
- **Calibration caveat:** `scales.h` must match the *hardware* RMSNorm output
  range. If accuracy is poor, re-run `calibrate_vit_tiny.py` against the hardware
  RMSNorm model, not a float reference.

---

## 7. Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| `DDR_INIT FAIL ... max polling` | DDR model stuck calibrating → add `+define+DDR_INTRFC+PSD_DDR` |
| `Branch decision is X` assertion | Uninitialised DDR read → ensure `SIM_PRELOAD_DDR` and the `mem` zero-init are in place |
| Block is a no-op / `W_Q[0]` reads 0 | DDR addressing broken → check `gen_ddr_sim_mem.py` prepend + `mem[local_address>>4]`; the startup sanity check now aborts on this |
| Output identical across runs / degenerate | RMSNorm collapse (small activations) → use quick-test synthetic activations, or fix activation scaling |
| Ran 196 patches instead of 1 | `SIM_QUICK_TEST` not active → it is now default; check you didn't pass `-DVIT_FULL_RUN` |
| Flag change had no effect | (Pre-fix) stale `test.o`. Now `build/.build_flags` forces a recompile when `CDEFINES`/`INCDIR` change |
| `make: invalid option -- 'D'` | (Pre-fix) unquoted `INCDIR`. Now quoted in `apps/Makefile`; `-D` flags pass through to libs |

---

## 8. Related docs

- [`vit_block_architecture.md`](vit_block_architecture.md) — XBOX / XLR datapath and the encoder block internals
- [`roadmap.md`](roadmap.md) — project phases and optimization backlog
- [`setup.md`](setup.md) — environment setup