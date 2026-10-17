# `trsoc_matmul_test`

Validates the **streaming matmul** on XLR2 (`CMD=0x04`, the `tr_matmul_ctrl`
sequencer) against a software reference — the correctness gate for the hardware
matmul used by `vit_inference`. It runs `tr_matmul_hw` on several shapes and
compares element-for-element. No DDR, no weight prep.

Shapes cover the SRAM blocking logic: 8×16 (single block), 48×192 (fills MEM0
exactly + a partial block), 8×768 (wide contraction), 32×192 (non-trivial requant).

Details of the datapath: [../architecture/hardware_matmul.md](../architecture/hardware_matmul.md).

## Run — simulation
From `$PULP_ENV/../sim`:
```tcsh
ddp23_make APP=trsoc_matmul_test
```

## Run — FPGA
From `runspace`:
```powershell
ddp23_comp_app  trsoc_matmul_test
ddp23_load_app  trsoc_matmul_test
ddp23_execute
```

## Flags
None.

## Expected output
```
=== TRSOC MATMUL_HW TEST START ===
  [PASS] T1 8x16  single-block (...)
  [PASS] T2 48x192 multi-block (...)
  [PASS] T3 8x768 wide-contract (...)
  [PASS] T4 32x192 requant (...)
=== ALL MATMUL_HW TESTS PASSED ===
```
A `[FAIL] … row N: hw=… ref=…` line pins the mismatch (staging vs blocking vs
requant). See [../known_issues.md](../../platform/known_issues.md) if the board hangs or prints
garbage.
