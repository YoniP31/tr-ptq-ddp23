# Building & Running Apps

Scope: building and running any app in simulation and on the FPGA. Audience: all users. Status: current.

This is the single reference for building and running any app in this repo, in
**both** targets:

- **Simulation** (Cadence Xcelium/`xrun`) on the Linux server — fast iteration, no board.
- **FPGA** (Cyclone IV, Windows + USB-Blaster + UART) — the real hardware.

For what each app *does*, see [apps/](../vit/apps/README.md). For first-time environment
setup, see [setup.md](setup.md). For synthesizing the bitstream, see
[fpga_synthesis.md](fpga_synthesis.md).

---

## 1. Simulation (Linux)

One command builds the app, elaborates the RTL, and runs the testbench:

```csh
cd $PULP_ENV/../sim
ddp23_make APP=<app_name>
```

`ddp23_make` compiles `apps/<app_name>/<app_name>.c` (plus the shared libs),
loads it into the SoC's instruction/data memory via `$readmemh`, and simulates.

### Passing RTL defines to the simulator

Verilog `+define+` macros go through `XRUN_FLAGS`:

```csh
# real DDR2 controller model (slow, cycle-accurate)
ddp23_make APP=hello_ddr XRUN_FLAGS="+define+DDR_INTRFC"

# pseudo-DDR (fast functional model)
ddp23_make APP=hello_ddr XRUN_FLAGS="+define+DDR_INTRFC+PSD_DDR"
```

### Passing C defines to the app

Firmware `-D` defines go through `INCDIR` (it reaches both the app and the
shared library build):

```csh
ddp23_make APP=vit_inference INCDIR="-DSIM_QUICK_TEST"
```

> `.build_flags` tracks `INCDIR`/`CDEFINES`, so changing a define forces a
> rebuild of the affected objects — no manual `clean` needed.

---

## 2. FPGA (Windows)

The FPGA flow assumes the bitstream is already synthesized and the board is
programmed (see [fpga_synthesis.md](fpga_synthesis.md)). Then, from the PowerShell
`runspace`:

```powershell
ddp23_comp_app  <app_name>     # cross-compile app + libs → .s19/.mif/loadh
ddp23_load_app  <app_name>     # stream the app into the SoC over UART
ddp23_execute                  # jump to reset vector; mirror the console
```

### Passing C defines to the FPGA app

Set the `APP_CDEFINES` environment variable **before** `ddp23_comp_app` (it is
applied to the app *and* the libs, which compile in one gcc invocation):

```powershell
$env:APP_CDEFINES="-DTR_PROFILE_PHASES"
ddp23_comp_app vit_inference
# ...
Remove-Item Env:APP_CDEFINES        # clear it when done (it is sticky per session)
```

The compile line echoes `(APP_CDEFINES=...)` so you can confirm the define took.

---

## 3. Global build flags (both targets)

These are C `-D` defines. In sim pass via `INCDIR="-D..."`; on FPGA via
`$env:APP_CDEFINES="-D..."`.

| Flag | Effect | Default |
|---|---|---|
| `TR_USE_HW_MATMUL` | Run matmul / attention / GELU / RMSNorm on the XBOX accelerator. | **on** (define `TR_SCALAR_FALLBACK` to opt out) |
| `TR_SCALAR_FALLBACK` | Force the pure-software reference datapath (for A/B accuracy checks). | off |
| `TR_PROFILE_PHASES` | Per-encoder-block cycle breakdown (`[PH] p1=… qproj=… attn=… …`). Measurement only. | off |

App-specific flags are documented in each app's page under [apps/](../vit/apps/README.md).

---

## 4. Data prep for `vit_inference`

The full ViT-Tiny app needs its INT8 weights (and optionally a real image) in DDR.
Host tools generate the DDR blobs:

```bash
# once: download + quantize + pack the ViT-Tiny weights (writes weights_hex.txt)
tools/scripts/vit_tiny/prepare_vit_weights.sh

# per image: quantize an image into the INT8 patch stream (writes image_hex.txt)
python3 tools/scripts/vit_tiny/gen_image.py --image photo.jpg
```

The firmware streams `weights_hex.txt` (cached in DDR via a residency sentinel)
and `image_hex.txt` (re-streamed every run) over UART. See
[apps/vit_inference.md](../vit/apps/vit_inference.md) for the full pipeline and
[../tools/README.md](../../tools/README.md) for the host tools.

---

## 5. Where things run

| Step | Target | Command |
|---|---|---|
| Quick functional check of any app | sim | `ddp23_make APP=<app>` |
| Iterate on firmware C | sim | `ddp23_make APP=<app> INCDIR="-D…"` |
| Iterate on XBOX RTL | sim | `ddp23_make APP=<app>` (re-elaborates RTL) |
| Synthesize bitstream | FPGA | see [fpga_synthesis.md](fpga_synthesis.md) |
| Run on real hardware | FPGA | `ddp23_comp_app` → `ddp23_load_app` → `ddp23_execute` |

Hit a wall (gibberish output, submodule mismatch, `.bss` overflow, …)? Those are
collected in [known_issues.md](known_issues.md), not scattered through this guide.
