# `tools/` — host-side Python for models, test vectors & weight prep

Everything here runs on the host (not the RISC-V target). It produces the C
headers, test vectors, and DDR weight images that the firmware apps consume.

```
tools/
├── infra/        shared library: quantization (quant.py), C emission (emit.py)
├── models/       INT8 reference models in NumPy (rmsnorm, flash_attn, vit_block, vit_tiny)
├── scripts/
│   ├── vit_tiny/ ViT-Tiny inference weight pipeline   → vit_inference app
│   └── testgen/  per-unit-test stimulus generators    → *_test apps
├── data/         generated outputs (mostly git-ignored — see data/README.md)
└── requirements.txt
```

Run every script from the repo root with `python3` (each locates the repo root
itself, so the working directory does not matter). Install deps once:
`pip install -r tools/requirements.txt`.

---

## Which script for which app?

### `scripts/testgen/` — unit-test stimulus → `*_test` apps

Each generator writes a `weights.h` (or test vectors) into its target app and
holds the matching NumPy **reference** used by `compare.py`.

| Script | Target app | Produces |
|--------|-----------|----------|
| `gen_rmsnorm_test.py` | `apps/rmsnorm_test` | `weights.h` + reference |
| `gen_flash_attn.py`   | `apps/flash_attn_test` | `weights.h` + reference |
| `gen_vit_block.py`    | `apps/vit_block_test` | `weights.h` + reference |
| `gen_multi_block.py`  | `apps/multi_block_test` | `weights.h` + reference |
| `compare.py`          | (driver) | diff a sim log against `gen_<model>.py`'s reference |

```bash
python3 tools/scripts/testgen/gen_vit_block.py          # regenerate weights.h
python3 tools/scripts/testgen/compare.py vit_block <sim_log>   # check sim output
```

### `scripts/vit_tiny/` — full ViT-Tiny inference → `apps/vit_inference`

The weight pipeline, in order. Most runs only need the last two steps; use the
wrapper unless you are re-exporting or re-calibrating.

| Step | Script | Produces |
|------|--------|----------|
| 1 | `export_vit_tiny.py` | `data/vit_tiny/weights_int8/*.npy`, `weights_float/`, `weight_scales.py` |
| 2 | `calibrate_vit_tiny.py` | `data/scales.h`, `data/scales.py` (per-layer requantizer scales) |
| 3 | `pack_weights.py` | `data/vit_tiny/weights.bin`, `data/weight_layout.h` (DDR address macros) |
| 4 | `gen_ddr_sim_mem.py` | `apps/vit_inference/ddr_sim_mem.hex` (`$readmemh` DDR image) |
| — | `gen_ddr_hex.py` | `weights_hex.txt` for the slow UART-load path (FPGA-with-pyshell only) |

**Wrapper** (do this before simulating `vit_inference`):

```bash
tools/scripts/vit_tiny/prepare_vit_weights.sh          # steps 3–4 (weights already exported)
tools/scripts/vit_tiny/prepare_vit_weights.sh --full   # steps 1–4 (re-export + re-calibrate; needs PyTorch)
```

See [`../docs/apps/vit_inference.md`](../docs/apps/vit_inference.md) for how the firmware
consumes these and the DDR addressing details.

---

## `infra/` and `models/`

- **`infra/quant.py`** — symmetric INT8 quantization, requantizer mult/shift derivation.
- **`infra/emit.py`** — formats NumPy arrays into C `weights.h` headers.
- **`models/`** — bit-accurate NumPy references for each hardware op; imported by
  the `testgen/` generators and by `vit_tiny/` calibration. The firmware is
  validated against these via `compare.py`.

Both are plain importable packages; the scripts add `tools/` to `sys.path`.

---

## Outputs & version control

Generated artifacts live under `data/` and are mostly git-ignored (see
[`data/README.md`](data/README.md)). The committed, build-critical outputs are
the small C/Python headers the firmware and references include:
`data/scales.h`, `data/weight_layout.h`, `data/scales.py`,
`data/vit_tiny/weight_scales.py`. Large regenerable data (`*.npy`, `weights.bin`,
`*.hex`, `weights_float/`) is ignored and rebuilt with the scripts above.