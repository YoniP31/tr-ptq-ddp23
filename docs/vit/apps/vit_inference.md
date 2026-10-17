# `vit_inference` — ViT-Tiny INT8 inference

Full **ViT-Tiny** image classification in INT8 on the RISC-V core + XBOX
accelerator, weights streamed from DDR, running end-to-end on the hardware.

- App: [`vit_inference.c`](../../../src/ips/pulpenix_sw/apps/vit_inference/vit_inference.c)
- Library: [`tr_tensor.c`](../../../src/ips/pulpenix_sw/apps/libs/tr_tensor_lib/tr_tensor.c)
- Model: 12 layers, seq 197 (196 patches + CLS), dim 192, 3 heads × 64, FFN 768, 1000 classes.

Hardware acceleration is the default build (matmul, attention, GELU, RMSNorm on
the accelerator — see [../architecture/hardware_matmul.md](../architecture/hardware_matmul.md)).

---

## 1. Pipeline

```
image ─▶ patch embed ─▶ +CLS ─▶ +pos ─▶ 12 × encoder block ─▶ class head ─▶ argmax
         (W_patch, HW)   (cls)   (pos)   (tr_vit_block_ddr)     (W_head)
```

Each encoder block (`tr_vit_block_ddr`, pre-norm) runs in three phases so weights
stream from DDR without a full matrix ever residing in the 192 KB TCDM:

| Phase | Work | On the accelerator |
|-------|------|--------------------|
| 1 | RMSNorm → `X_norm`; K, V for all tokens | weight-stationary matmul |
| 2 | Per token: Q-proj, attention (per head), O-proj + residual | matmul + materialized AV |
| 3 | Per token: RMSNorm, FFN (GELU gate + down) + residual | weight-stationary matmul |

---

## 2. Data preparation (host)

Run from the repo root (`$PULP_ENV`).

```bash
# once — download, quantize, pack the ViT-Tiny weights (writes weights_hex.txt + weight_layout.h)
tools/scripts/vit_tiny/prepare_vit_weights.sh          # add --full to also export + calibrate

# per image — quantize an image into the INT8 patch stream (writes image_hex.txt)
python3 tools/scripts/vit_tiny/gen_image.py --image photo.jpg     # omit --image for a test pattern
```

`gen_image.py` also prints the reference top-5 (float and INT8) so you know what
class to expect. Both `*_hex.txt` files are written into the app dir and streamed
to DDR by the firmware — weights are cached across resets (residency sentinel);
the image is re-streamed every run. See [../../tools/README.md](../../../tools/README.md).

---

## 3. Run — FPGA

From the Windows `runspace` (board already programmed — see
[../fpga_synthesis.md](../../platform/fpga_synthesis.md)):

```powershell
ddp23_comp_app  vit_inference     # hardware path is default; no flags needed
ddp23_load_app  vit_inference
ddp23_execute
```

To add a build flag (e.g. profiling), set it before compiling:

```powershell
$env:APP_CDEFINES="-DTR_PROFILE_PHASES"
ddp23_comp_app  vit_inference
Remove-Item Env:APP_CDEFINES
```

## 4. Run — simulation

From the sim directory (`$PULP_ENV/../sim`). Ensure `ddr_sim_mem.hex` exists
(`prepare_vit_weights.sh`). Quick-test mode (1 block, seq 4, synthetic input) is
the sim default:

```tcsh
ddp23_make APP=vit_inference \
  XRUN_FLAGS="+define+DDR_INTRFC+PSD_DDR+SIM_PRELOAD_DDR" TIMEOUT=50000000000
```

Full model in sim (correct, but very slow — what the FPGA runs by default):

```tcsh
ddp23_make APP=vit_inference INCDIR="-DVIT_FULL_RUN" \
  XRUN_FLAGS="+define+DDR_INTRFC+PSD_DDR+SIM_PRELOAD_DDR" TIMEOUT=50000000000
```

---

## 5. Flags

Firmware `-D` defines. Sim: pass via `INCDIR="-D…"` (reaches app **and** libs).
FPGA: set `$env:APP_CDEFINES="-D…"` before `ddp23_comp_app`.

| Define | Default | Effect |
|--------|---------|--------|
| `VIT_FULL_RUN` | on (FPGA) | Full model: 196 patches, 12 blocks, 1000 classes |
| `SIM_QUICK_TEST` | on (sim) | 1 patch / 1 block / seq 4 + synthetic activations |
| `DDR_UART_LOAD` | on (FPGA) | Stream `weights_hex.txt` / `image_hex.txt` into DDR over UART |
| `DDR_LOAD_BYTES=N` | auto | Weight bytes to stream (quick-test: layer 0 only) |
| `TR_SCALAR_FALLBACK` | off | Force the software datapath (A/B vs the accelerator) |
| `TR_PROFILE_PHASES` | off | Per-block cycle breakdown (`[PH] …`) |
| `TR_ATTN_DEBUG` | off | Compare hardware vs software attention for token 0 |

Run mode auto-selects only when neither `VIT_FULL_RUN` nor `SIM_QUICK_TEST` is set.

RTL-only defines (sim, via `XRUN_FLAGS="+define+…"`): `DDR_INTRFC` (DDR hardware),
`PSD_DDR` (fast DDR model), `SIM_PRELOAD_DDR` (`$readmemh` weights at t=0).

---

## 6. Memory budget (TCDM ≈ 192 KB)

`x` (37.8 KB) + `K_buf`/`V_buf`/`X_norm` (3 × 37.8 KB) + attention scratch + the
shared weight tile ≈ 185 KB. It is packed tight — adding large statics or format
strings can overflow `.bss` into the stack (a link error). See
[../known_issues.md](../../platform/known_issues.md#firmware--memory).

---

## 7. Expected result & caveats

The class is **input-dependent** (regenerate `image_hex.txt` from a different image
and it changes) and the patch embedding is bit-exact to the host reference. It is
**not yet an accurate classification** — the INT8 model's activations fall below
the hardware RMSNorm valid range and saturate. That is a calibration limitation,
not a datapath bug; details in
[../known_issues.md](../../platform/known_issues.md#numerics--model-accuracy).

---

## 8. Related

- [../architecture/hardware_matmul.md](../architecture/hardware_matmul.md) — the accelerated matmul & attention
- [vit_block_architecture.md](../architecture/vit_block_architecture.md) — XBOX / XLR datapath *(technical)*
- [../known_issues.md](../../platform/known_issues.md) — caveats & troubleshooting
