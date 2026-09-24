# vpu_precision

Numbers for the tr_nonlinear_vpu paper tables (six formats Q4.4/Q4.6/Q4.8/Q6.4/Q8.4/Q12.4).

- `tr_vpu_model.py` — bit-true Python model of the VPU datapath (single live model).
- `gen_final.py {constants|errors|summary|all}` — frozen constants, error tables, summary.
- `run_rtl_checks.sh` — runs the RTL verification scripts and saves the logs `summary` needs.
- `results/` — tracked: `FINAL_SUMMARY.md`, `final_error_{inrange,sigma16,outlier}.csv`.
- `out/` — ignored, regenerable (`frozen_*.csv`, `rtl_*_final.log`).

Full walk-through: [`../../README.md`](../../README.md).
