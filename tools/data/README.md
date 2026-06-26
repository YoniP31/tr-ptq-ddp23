# `tools/data/` — generated model data

Outputs of the `tools/scripts/` pipelines. Most of this is **generated and
git-ignored**; only the small build-critical headers are committed. Rebuild
everything with `tools/scripts/vit_tiny/prepare_vit_weights.sh`.

## Layout

```
data/
├── scales.h            [tracked]   per-layer INT8 requantizer scales (C)   ← #included by vit_inference.c
├── scales.py           [tracked]   same scales, Python (for reference models)
├── weight_layout.h     [tracked]   DDR byte-offset macros for each tensor   ← #included by vit_inference.c
└── vit_tiny/
    ├── weight_scales.py [tracked]  float→INT8 per-tensor scales
    ├── weights_float/   [ignored]  original float checkpoint tensors
    ├── weights_int8/    [ignored]  exported INT8 tensors (*.npy)
    ├── weights.bin      [ignored]  packed flat DDR image (~5.7 MB)
    └── ddr_sim_mem.hex  [ignored]  $readmemh image (also written to the app dir)
```

## What's committed vs. generated

| Kind | Files | In git? | Rebuilt by |
|------|-------|---------|-----------|
| Calibration scales | `scales.h`, `scales.py`, `vit_tiny/weight_scales.py` | ✅ tracked | `export_vit_tiny.py` + `calibrate_vit_tiny.py` |
| DDR layout header | `weight_layout.h` | ✅ tracked | `pack_weights.py` |
| INT8 weights | `vit_tiny/weights_int8/*.npy` | ❌ ignored | `export_vit_tiny.py` |
| Float checkpoint | `vit_tiny/weights_float/` | ❌ ignored | `export_vit_tiny.py` |
| Packed binary / hex | `weights.bin`, `*.hex`, `*.txt` | ❌ ignored | `pack_weights.py`, `gen_ddr_sim_mem.py` |

The scale headers are tracked because they require the calibration dataset to
regenerate; the large weight tensors are ignored because they are bulky and
deterministically reproducible from the exported checkpoint.