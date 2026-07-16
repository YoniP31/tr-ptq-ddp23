# `trsoc_test`

Exercises XLR2 (`xbox_xlr_trsoc`) in **single-tile** mode — the full pipeline for
one M×N tile: matmul → requantizer → nonlinear VPU. It drives each VPU mode
(GELU, Softmax, RMSNorm) and the linear matmul+requant path, with hardcoded inputs
and known-good expected values printed inline. Self-contained (no weight prep).

This is the basic "is XLR2 alive and correct" test; for the multi-tile streaming
matmul use [`trsoc_matmul_test`](trsoc_matmul_test.md).

## Run — simulation
From `$PULP_ENV/../sim`:
```tcsh
ddp23_make APP=trsoc_test
```

## Flags
None.

## Expected output
```
=== TRSOC TEST START ===
[TEST 1] GELU
[TEST 2] Softmax
[TEST 3] RMSNorm
[TEST 4] Linear (dot+requant) + GELU
=== TRSOC TEST FINISH ===
```
Each test prints the accelerator result next to the expected value and the HW
cycle count.
