# `iscas_paper_support/` — data backing the ISCAS paper's hardware-primitive analysis

CSVs only — no code here. They support the "Deep-dive: hardware primitive fidelity"
section of [`../vit_inference_completion_plan.md`](../vit_inference_completion_plan.md#deep-dive-hardware-primitive-fidelity-iscas-paper-support),
which is the prose write-up these numbers back. The generating code lives in
`tools/scripts/vpu_precision_archive/` and `tools/scripts/vpu_precision/`, not here.

| File | Generator | Contents |
|---|---|---|
| `gelu_error.csv` | `vpu_precision_archive/hw_function_accuracy.py --csv-dir` | `gelu_hw` vs. exact GELU, every INT8 code (current, un-retuned coefficients). |
| `gelu_error_retuned.csv` | `vpu_precision_archive/gelu_retune_experiment.py` | MSE-optimal retuned coefficients vs. the current ones — the "retuning doesn't help" result. |
| `softmax_error.csv` | `vpu_precision_archive/hw_function_accuracy.py --csv-dir` | `softmax_row` (CPU routine, `tr_tensor.c`) TVD/KL sweep by row spread (nats). |
| `softmax_error_hw.csv` | `vpu_precision_archive/hw_function_accuracy.py --csv-dir` | `softmax_hw` (the separate RTL primitive, `SM_P1..SM_P4`, CMD=0x01, fixed N=8) — same sweep, first-ever characterization of this primitive. |
| `streaming_softmax_error.csv` | `vpu_precision_archive/hw_function_accuracy.py --csv-dir` | Bit-true model of chaining `softmax_hw` across tiles via logsumexp merge, row length 8–2048 — confirms error doesn't accumulate. |
| `rmsnorm_error.csv` | `vpu_precision_archive/hw_function_accuracy.py --csv-dir` | `rmsnorm_hw` vs. exact, swept by target Σx² — shows the ~3000 floor. |
| `rmsnorm_error_signguard_fixed.csv` | `vpu_precision_archive/hw_function_accuracy.py`'s `rmsnorm_sweep(hw_fn=rmsnorm_hw_signguard_fixed)` | Same sweep with the proposed sign-guard fix — not wired into the script's own `--csv-dir` CLI path, run directly. Before/after pair with `rmsnorm_error.csv`. |
| `ibert_gelu_error.csv`, `ibert_softmax_error.csv`, `ibert_rmsnorm_error.csv` | `vpu_precision/ibert_function_accuracy.py --csv-dir` | Same-shape sweeps against the I-BERT baseline units, for a direct accuracy comparison against this project's own backbone. |
| `budget.csv`, `budget_v2.csv` | none in the current tree | Top-1/Δ-vs-FP32 accuracy-budget tables matching the per-operator tables in `vit_inference_completion_plan.md`. Historical — kept for provenance, not regenerable by any script currently in the repo. |

All of these are frozen results, not tracked build outputs — regenerate the live
ones with the commands each generator script documents in its own `--help` /
module docstring.
