# Gate-level power flow (copies)

Copies of the scripts that produced `docs/llama/gate-level-power.md`, as run on 2026-12-04/05. `gen.py` reads the golden package `golden_vectors.npz`. They use absolute paths and run from the working folders
under `/project/test_project/users/yonatap/ws/TR-PTQ_runs/` (`gls/`: testbenches, simulations; `hier/`: Genus power runs; `udot/`: synthesis of `u_dot`), not from
this directory. Netlists of the VPU and the dedicated modules: `TR-PTQ_runs/gated_io10/export/` (synthesis of `tr-vpu_rtl` `353d5e4`).

| Script | Purpose |
|---|---|
| `gen.py` | writes the six 16-tile testbenches and their data (VPU and dedicated modules) |
| `gen_ibert.py` | the same testbenches for the three `ibert_*` modules |
| `sim.sh` | RTL and netlist (SDF) simulation (all six by default, or the names given), output comparison, VCDs |
| `hier.tcl` | Genus power report from a VCD, total and by hierarchy |
| `run_single_tile.sh` | hierarchical reports of the original single-tile RTL pilots |
| `run_gls.sh`, `summarize_mt.py` | power runs of the 16-tile pilots and their tables |
| `dot_m4n8.sv`, `synth.sh` | wrapper (SoC parameters M = 4, N = 8) and synthesis of the matmul dot engine |
| `gen_dot_data.py`, `dot_b.hex`, `gen_dot.py`, `sim_dot.sh`, `power.sh` | operands (activation vector in `dot_b.hex`), testbench, simulations and power of the dot engine |
