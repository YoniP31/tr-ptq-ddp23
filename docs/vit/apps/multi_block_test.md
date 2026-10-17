# `multi_block_test`

Stacks several ViT encoder blocks (output of block *n* → input of block *n+1*) and
checks each output token against a NumPy reference. It verifies inter-block
dataflow — residual accumulation and activation scales holding across layers —
before the full 12-layer model. Same block as [`vit_block_test`](vit_block_test.md),
chained.

## Prerequisite — generate test vectors
The app `#include`s a generated `weights.h`. Run from the repo root (`$PULP_ENV`):
```bash
python3 tools/scripts/testgen/gen_multi_block.py
```

## Run — simulation
From `$PULP_ENV/../sim`:
```tcsh
ddp23_make APP=multi_block_test
```

## Flags
Global tensor-lib flags: `TR_SCALAR_FALLBACK` via `INCDIR="-DTR_SCALAR_FALLBACK"`.

## Expected output
```
=== MULTI BLOCK TEST (N layers) ===
  PASS  tok 0
  ...
=== RESULTS: N passed, 0 failed ===
=== MULTI BLOCK TEST FINISH ===
```

## Cross-check against the reference
```bash
python3 tools/scripts/testgen/compare.py multi_block <sim_log>
```
See [../../tools/README.md](../../../tools/README.md) for the testgen scripts.
