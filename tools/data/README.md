# tools/data: Llama data

| Path | Content | In git |
|---|---|---|
| `llama32_1b/calib_scales.npz` | static activation scales | yes |
| `llama32_1b/golden/recommended.npz` | golden vectors and tables (input rows of the test generators), written by `scripts/llama32_1b/export_golden.py` | yes |
| `llama32_1b/cache/` | captured activations (about 185 MB), written by `gather_activations.py` | no |
| `llama32_1b/hf_checkpoints/` | downloaded checkpoints | no |
