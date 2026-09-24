# vpu_precision_archive

Earlier VPU precision-analysis rounds, kept for provenance. **Frozen — not maintained.**
The live model is `../vpu_precision/tr_vpu_model.py` (verified identical to these
modules for the functions the current pipeline uses). These scripts still run
(they import each other from this folder) and write to an ignored `out/` here.

`precision_sweep` -> `precision_analysis` -> `_v2` -> `_v3` -> `_v4` are successive rounds;
`hw_function_accuracy`, `gelu_retune_experiment` and `gen_post_rtl_error_table` are one-off studies.
