# `vit_block_test`

Runs **one** complete pre-norm ViT encoder block (RMSNorm → Q/K/V → attention →
O-proj → FFN, with residuals) with weights held in TCDM, and checks every output
token against a NumPy reference. This is the block validated before stacking it
into the full model.

## Prerequisite — generate test vectors
The app `#include`s a generated `weights.h` (inputs, weights, and expected
outputs). Run from the repo root (`$PULP_ENV`):
```bash
python3 tools/scripts/testgen/gen_vit_block.py
```

## Run — simulation
From `$PULP_ENV/../sim`:
```tcsh
ddp23_make APP=vit_block_test
```

## Flags
Global tensor-lib flags: `TR_SCALAR_FALLBACK` (software path) via
`INCDIR="-DTR_SCALAR_FALLBACK"`.

## Expected output
```
=== VIT BLOCK TEST ===
  PASS  tok 0
  ...
=== RESULTS: N passed, 0 failed ===
=== VIT BLOCK TEST FINISH ===
```

## Cross-check against the reference
```bash
python3 tools/scripts/testgen/compare.py vit_block <sim_log>
```
See [../../tools/README.md](../../../tools/README.md) for the testgen scripts.
