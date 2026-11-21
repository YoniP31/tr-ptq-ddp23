# Llama on the VPU: accuracy study

Scope: how the VPU changes were found and chosen. Audience: researchers and anyone who wants to re-run or extend the study.
Status: complete. Current result (frozen design, RTL `353d5e4`, Q6.6 RMSNorm code): whole path against each model's own all-exact W8A8 dataflow, 300 windows of 256 tokens, +1.80% (Llama-3.2-1B), +1.61% (3B), +2.44% (3.1-8B); at 2048 tokens +2.07%, +1.60%, +2.38%. The sections are in the order the work was done: operator-level study on short prompts, first perplexity readings and GPU ablations (36 windows, older designs), the candidate hardware, then the frozen design (leave-one-out, end-to-end check, validation on larger models). Numbers in the earlier sections describe the design at that stage, not the frozen one.

## Part 1: design history

The sections up to "Integer model of the candidate hardware" record how the design was found: an operator-level study on short prompts, then perplexity on
36 windows of 256 tokens with designs that were later changed. Their numbers describe the design at that stage. The frozen design starts at Part 2.

### Method

- **Backbone.** The production W8A8 checkpoint; one nonlinear operator at a time is replaced by the bit-level model
  of the VPU, then all three together.
- **Operator metric.** Relative RMSE on real captured activations. RMSNorm: median over residual vectors with each
  layer's real gamma, first token excluded. SwiGLU: median over (token, layer) rows of `silu(gate) * up`, excluding the
  0.002% of elements with `abs(gate) > 7.94` (they carry 87% of the output energy and stay clipped). Attention: mean over
  layers, short and about 75-token prompts. The floor is int8 quantization alone.
- **End-to-end metric.** 16-layer logit correlation against fp16 on 4 short prompts, plus relative RMSE of the logits and
  next-token match.
- **Attribution.** Replace one pipeline stage by exact float to find the dominant error, then add one change to the
  shipped design and remove one from the recommended design.

### Results

Operator level:

| Operator | As shipped | `RECOMMENDED` | Floor |
|---|---|---|---|
| RMSNorm | 14.70% | 5.60% | 3.7% |
| SwiGLU (row median) | 34.3% (compiled model 33.1%) | 10.18% | about 4.8% |
| attention, short / long prompts | 13.14% / 11.13% | 6.04% / 6.01% | about 5.0% / 5.4% |

End to end, one operator replaced and the others exact (mean correlation of 4 prompts; exact = 0.9938):

| Operator | As shipped | New |
|---|---|---|
| RMSNorm | 0.8673 (3/4 tokens) | 0.984 |
| SwiGLU | 0.5095 (0/4 tokens) | 0.9836 (4/4) |
| attention | 0.9910 | 0.9933 |

The errors add roughly: all three together give 0.9687 (`RECOMMENDED`), 4/4 tokens.

### Change classification

**Cannot do without** (large effect, no cheap substitute):

| Change | Evidence |
|---|---|
| Piecewise-linear mantissa fit in the ln (at least one segment, true constants) | removing it: SwiGLU +8.2 pt (10.2 to 18.4), attention +7.0 / +5.1 pt; RMSNorm indifferent |
| Rounding in the RMSNorm shifts (mean, halving, output) | alone 14.70 to 7.74%; removing it from `RECOMMENDED` +2.1 pt; one adder |
| Programmable `log2N` in the sum path | structural: the shipped path is N=8 and a plain shift floors small means to 0 |
| SwiGLU per-row output gain | removing it: row median +4.5 pt, energy-weighted 11.9 to 43.5% (saturation). A static per-layer gain is worse than none |
| SwiGLU wide silu intermediate (12 bits) | 8 bits +4.6 pt; 10 bits +0.6; 12 bits +-0 |
| SwiGLU sigmoid at 5 or more fractional bits | 4 bits +2.9 pt against 6; 5 bits +0.6 |
| Softmax: expose `z`, CPU row max, skip fully masked tiles | structural; skipping is invisible up to 80 keys but 4.1% against 12.9% at 1024 keys (synthetic) |

**Knobs** (area against accuracy, operator level):

| Knob | Effect |
|---|---|
| ln segments 1 / 2 / 4 | SwiGLU 11.5 / 10.2 / 10.2; attention 6.45 / 6.13 / 6.08. Two is enough |
| shared ln bits B = 4 / 5 / 6 / 7 / 8 | SwiGLU 13.2 / 10.6 / 10.2 / 10.2 / 10.3. One unit at 6 matches per-operator widths |
| ln constant bits 6 to float | no measurable change down to 6 |
| SwiGLU sigmoid bits 4 / 5 / 6 / 8 | 13.1 / 10.8 / 10.2 / 10.0 |
| `scratch_a` bits 14 / 12 / 10 / 8 | 10.20 / 10.18 / 10.82 / 14.76 |
| RMSNorm extra mean bits k = 0 / 1 / 2 / 3 | 6.22 / 6.09 / 6.08 / 5.99 |
| RMSNorm `inv_rms` extra bits 0 / 4 / 8 | 6.59 / 5.99 / 5.99 |
| softmax renormalization (one divide per row) | attention 6.13 to 5.44; not worth a divider |

**Dropped** (no benefit or harmful): RMSNorm dynamic output shift, static per-layer SwiGLU gain, static gate scale, a
saturating cast (never triggers on real data), a larger exp anchor table, wider global fractional bits or `W_MAC`,
additive log constants, ln bits above 6.

### SwiGLU gain realization

The row gain needs a maximum over an 8192-element row, while the VPU holds 8 lanes. Studied in
`tools/scripts/llama32_1b/swiglu_gain_study.py`:

| Scheme | Result |
|---|---|
| two passes (pass 1 tracks the maximum, pass 2 requantizes) | bit-identical to the exact gain; **built** |
| online rescale (write at a running gain, shift the written values when the maximum grows) | same final gain, 0.9814 end to end, about 3.2 rescale events per row and 0.4 row lengths of re-shifts; not built |
| cheap bounds (`max(silu) * max(up)` and offsets) | 2.0 bits loose on median; a +2 offset clips energy-heavy rows (0.9667); a row-class rule fails |
| static per-layer gain, no gain | 0.9503 / 3 of 4 tokens without a gain |

Capping the gain at `e <= 10` (no left shift) changes nothing on real rows (`e` between -3 and 2) and end to end
(0.9836).

### Ablations

RMSNorm (operator level, %). "Shipped-like" = floor shifts, narrow `inv_rms`, fixed Q4.4, k = 0:

| Add one to shipped | % | Leave one out of the earlier bundle | % |
|---|---|---|---|
| shipped | 14.70 | bundle | 5.99 |
| + rounding | 7.74 | - rounding | 8.09 |
| + ln 2 segments | 9.37 | - ln fit | 6.09 |
| + k = 3 | 11.19 | - k | 6.22 |
| + `inv_rms` 8 bits | 12.46 | - `inv_rms` bits | 6.59 |

Any subset of three changes reaches about 0.98 end to end; the changes are largely redundant.

SwiGLU (row median / energy-weighted %):

| Add one to shipped-like | | Leave one out of `RECOMMENDED` | |
|---|---|---|---|
| shipped-like | 34.3 / 47.7 | `RECOMMENDED` | 10.2 / 12.0 |
| + ln 2 segments | 19.5 / 44.3 | - ln fit | 18.4 / 15.6 |
| + 6 sigmoid bits | 23.5 / 45.1 | - 6 sigmoid bits | 13.1 / 13.2 |
| + wide silu | 31.6 / 47.1 | - wide silu | 14.8 / 13.6 |
| + dynamic gain | 32.8 / 23.2 | - gain | 14.7 / 43.5 |

### Configurations (`tools/models/vpu_ops.py`)

| | ln | RMSNorm | SwiGLU |
|---|---|---|---|
| `RECOMMENDED` | 2 segments, B = 6, 8-bit constants | k = 2, `inv_rms` +4 bits, rounded | 6 sigmoid bits, 12-bit scratch, dynamic gain, cap 10 |
| `HW` (the frozen design) | as `RECOMMENDED` | reciprocal-sqrt unit fed by the rounded mean, 12-bit Q6.6 output | 64-entry symmetric sigma table, 12-bit output |

`RECOMMENDED` was the result of the operator-level study; `HW` is `RECOMMENDED` with the changes of the perplexity study below and is what the RTL
implements (`353d5e4`). A cheaper software-only configuration was also evaluated during the study and retired.

### Reproducing the operator-level study

Run from the repository root.

| Task | Command |
|---|---|
| capture real activations once | `python3 tools/scripts/llama32_1b/gather_activations.py` |
| operator-level ablation | `python3 tools/scripts/llama32_1b/ablate.py [T0 ... T12]` |
| stage ablation | `python3 tools/scripts/llama32_1b/stage_ablation.py rmsnorm\|swiglu\|attention` |
| end-to-end check | `python3 tools/scripts/llama32_1b/e2e_eval.py recommended hw` (also `exact`, `rms:<knob=v,...>`, `sw:...`, `att:...`) |
| gain study | `python3 tools/scripts/llama32_1b/swiglu_gain_study.py` |
| golden vectors | `python3 tools/scripts/llama32_1b/export_golden.py` |

The activation cache (about 185 MB) and the checkpoints are git-ignored and regenerated or downloaded locally.

### First perplexity reading

First full-distribution measurement, with the host build of the firmware (bit-exact with the platform): WikiText-2 test, 36 consecutive windows of 256
tokens (BOS first; the token after BOS is not scored), 9,144 scored tokens. Reproduce with `ppl_prepare.py`, `ppl_host_worker.sh` (`llama_host --ppl`),
`ppl_ref.py fp16|w8a8`; the per-token results are in `tools/data/llama32_1b/oracle/ppl_nll.npz`.

| Model | Perplexity | Mean nll |
|---|---|---|
| fp16 checkpoint | 25.07 | 3.222 |
| W8A8 checkpoint, exact math | 25.65 | 3.244 |
| firmware dataflow (hardware operators) | 28.13 | 3.337 |

The hardware costs +0.115 nll over fp16 (+12.2% perplexity, standard error 0.006), of which +0.093 (+9.7%) is the VPU approximations on top of the W8A8
checkpoint. All 36 windows are worse than fp16 (gap 0.03 to 0.26 nll). This is larger than the logit correlation of 0.97 on four prompts suggests, and it is the
number the sweeps must reduce.

### Operator ablation on the GPU

`tools/models/fw_torch.py` is the firmware dataflow as batched PyTorch (bit-identical logits to `fw_model.py` on CPU; on the GPU the window-0 nll matches the host build to 7e-14).
Every operator can be switched to its exact float counterpart or to a single-effect probe, so each approximation is measured alone against the all-exact firmware
dataflow (int8 matmuls and LM head, BOS from the image): 36 windows of 256 tokens, baseline perplexity 25.526 (`ablate_ppl.py`, results in
`tools/data/llama32_1b/ppl/ablation_w256/`, tables by `export_tables.py`, rows of the inverse-rms register by `diag_rms.py`). The all-hardware path reproduces the host build (28.134).

| Operator alone (others exact) | Cost |
|---|---|
| RMSNorm hardware | +6.81% |
| SwiGLU hardware | +3.18% |
| Integer attention with VPU tiles (static int8 q/k/v +0.24, Q4.4 score codes +0.47) | +0.19% |
| all three | +10.22% (the parts add up almost linearly) |

RMSNorm: inverse-rms register +3.0% (median error of the register 2.3% per row, worst 10.5%; not a mean-square resolution effect: `rms_k` 3 to 6 changes the cost by under 1 point),
Q4.4 output clip at +-8 +2.7%, 8-bit input code +0.24%, output rounding +0.16%. ln1 +2.7%, ln2 +3.0%, final norm +0.07%; per layer the cost is spread (layer 15 +1.7%, others up to +0.7%).
SwiGLU: 8-bit output with the power-of-two row gain +2.1% (with an exact row scale it is free, -0.05%), sigma table +0.5%, gate rounding +0.64%, 8-bit up code +0.29%,
gate clip -0.01% (a wider gate path buys nothing), 12-bit scratch 0. Layer 1 +0.94% and layer 15 +0.62% are the largest SwiGLU layers.
Things that did not help: folding gamma into the next weights (the control alone costs +1.0%), per-row dynamic output shift (+5.4% against +6.8%), Q6.2 output (+7.8%), SwiGLU
direct int8 into the down projection without the dequantize/requantize round trip (+2.4% against +3.2%).

Fixes that do help (software models of the candidate hardware; none is in the RTL yet):

| Change | RMSNorm alone | SwiGLU alone |
|---|---|---|
| today | +6.81% | +3.18% |
| Q5.3 output code (clip +-16, resolution 1/8; a shift constant) | +4.07% | |
| dedicated reciprocal-sqrt unit (leading-one detector, 256-entry mantissa table, 2^(-k/2) factor, 16-bit entries) | +3.92% | |
| both | **+1.36%** (a perfect register would give +1.49%) | |
| exact SwiGLU output scale (one multiplier instead of the power-of-two shift) | | **+1.42%** |
| all of the above, with integer attention | **+3.46%** total | |
| 12-bit output codes instead of 8-bit (RMSNorm Q5.7 or Q6.6 with the reciprocal-sqrt unit; SwiGLU output with the same power-of-two gain; the next linear requantizes exactly, so no multiplier) | **+0.1 to +0.6%** (Q5.7: +0.57%, Q6.5: +0.12%, within the ~0.3% noise of the run) | **+1.62%** (16 bits: +1.16%) |
| reciprocal-sqrt unit, 12-bit RMSNorm code and 12-bit SwiGLU code, with integer attention | **+2.38%** total (+1.9% against the earlier float W8A8 reference) | |

#### Table sizes for the candidate hardware

Same protocol (36 windows, 9,144 tokens; differences under about 0.4% are noise: the sweeps are not monotone). Variants are `ablate_ppl.py` groups `sigma`, `sigma2`, `rsqtab`, `rsqtab12`, `combined`.

| Table | Variant | Cost |
|---|---|---|
| SwiGLU sigma (SwiGLU alone, 8-bit output) | today, 256 x 6 b | +3.18% |
| | correctly rounded 256 x 6 b | +3.46% (the table contents are not the problem; 8 fractional bits: +2.64%) |
| | symmetric (negative codes use 64 - table[-x]; today's table is symmetric except at code 0), 128 entries / 64 entries / 32 entries / 16 entries | +3.46% / +3.34% / +4.31% / +5.90% |
| | shared exp (8 fractional bits) + 64-entry reciprocal table instead of the ROM | +3.22% (+1.48% against +0.94% at 12-bit scratch) |
| RMSNorm reciprocal-sqrt mantissa table, Q5.3 output | 256 x 16 b ... 8 x 8 b | +1.2 to +1.8%, no trend with size |
| RMSNorm reciprocal-sqrt mantissa table, Q5.7 (12-bit) output | 256 x 16 b / 32 x 16 b / 16 x 16 b / 8 x 12 b / 4 entries | +0.57% / +0.20% / +1.10% / +0.69% / +2.3% |

Combined, whole firmware path (reciprocal-sqrt unit with 12-bit RMSNorm code, 12-bit SwiGLU code, integer attention):

| RMSNorm table / sigma table | Cost |
|---|---|
| 256 x 16 b / 256 x 6 b (the +2.38% row above) | +2.38% |
| 32 x 12 b / 64 x 6 b symmetric (7-bit entries 0..64) | **+2.14%** |
| 16 x 12 b / 64 x 6 b symmetric | +1.96% |
| 32 x 16 b / 64 x 6 b symmetric | +1.41% |
| 32 x 12 b / 64 x 6 b symmetric, entries clipped to 1..63 (6 bits, as in `sigma_rom`) | +2.53% |
| 32 x 12 b / 32 x 6 b symmetric, clipped | +3.00% |

With float attention the same configuration costs +1.98%: RMSNorm alone +0.16%, SwiGLU alone +0.94% (SwiGLU is almost all of what remains).

Parity folded into the reciprocal-sqrt table (`rsq7b12p`: index = parity of (log2 n - k) and the top t mantissa bits; entries below 2 with one integer bit; one shift, one rounding, no sqrt(2) multiplier), group `rsqpar`:

| Table (2 x 2^t entries x bits) | RMSNorm alone | Whole path (64-entry sigma, 12-bit SwiGLU, integer attention) |
|---|---|---|
| t5, 12 b (64 x 12) | +0.16% | +1.92% |
| t5, 16 b | +0.20% | +1.41% |
| t4, 12 b (32 x 12 = 384 b) | +0.76% | **+1.60%** |
| t3, 12 b (16 x 12) | +0.16% | +2.28% |
| t3, 10 b / 14 b | +0.64% / +0.70% | +2.54% / +1.90% |
| t2, 12 b (8 x 12) | +2.57% | +4.13% |

Eight entries is too few; 16 to 64 entries are equal within noise.

#### Integer model of the candidate hardware (`vpu_ops.HW`)

`vpu_ops.HW` is the knob-driven integer definition of the candidate hardware. RMSNorm: reciprocal-sqrt unit (`rsq_inv_mk`) fed by the rounded mean `mk` that the ln lane already receives, so it shares the ln unit's leading-one finder and normalizer: `mk = 2^k (1 + f)`, table of 2 x 32 12-bit entries indexed by `k & 1` and the top 5 bits of `f` (entries below 2, one integer bit), one shift, one half-up rounding, cap 4095; Q6.6 output code (12 bits; Q5.7 until the validation on larger models, see below). SwiGLU: 64-entry symmetric sigma table on `|x| >> 1` (negative codes: 64 - entry; 7-bit entries 0..64), gain chosen for the 12-bit range, 12-bit output code. Tables: `export_tables.py hw` -> `tables_hw.npz`. `fw_torch.py` and the numpy model `fw_model.py` give bit-identical logits (`test_fw_torch.py 12 hw`); the C++ golden model (`rmsnorm2`, `swiglu2` in TR-PTQ `emulation/`) matches on all generated rows. For typical rows (mean square of 64 codes^2 or more) the register is within about 1% of the ideal; it is coarser only for very small means (`mk` has 6 fractional bits; up to 9% for a mean around 8 to 16).

Large sample (design selection, measured with the Q5.7 code; the frozen design's numbers are in the leave-one-out and validation sections): 300 windows of 256 tokens (`ppl_prepare.py 300 256 windows_300.npy`, 76,200 scored tokens), baseline perplexity 22.846 (the 36-window set has baseline 25.526; differences under about 0.4% there are noise, under about 0.1% here). Group `big`.

| Configuration | Cost |
|---|---|
| RMSNorm alone, `mk`-fed 64 x 12 b (chosen configuration) | +0.55% |
| RMSNorm alone, sum-of-squares-fed 32 / 64 entries; `mk`-fed 32 entries | +0.53% / +0.45% / +0.59% |
| RMSNorm alone, ideal ln/exp route, log-domain value at 4 / 6 fractional bits (`rlnf`) | +1.23% / +0.44% |
| SwiGLU alone (12-bit output, 64-entry sigma) | +0.96% |
| RMSNorm + SwiGLU, float attention | +1.63% |
| **both + integer attention (whole path)** | **+2.08%** (sum-of-squares-fed, 64 entries: +1.95%) |

Feeding the unit from `mk` instead of the raw sum of squares costs 0.1% or less. The ln/exp route needs about 6 fractional bits at the ln-to-exp interface (today Q4.4) to match the table; the ISCAS format sweep prices that at +6.2k for the backbone (Q4.4 to Q4.6, whole-VPU format change) against about 0.8k bits of table. On the 36-window set the same configurations read +1.69% (sum-fed, 32 entries) and +2.44% (`mk`-fed, 64 entries): sampling noise.

## Part 2: the frozen design

### Contribution of each part of the frozen design (leave-one-out)

Each row takes the frozen design (`tables_hw.npz`, RTL `353d5e4`: Q6.6 RMSNorm code; whole path: RMSNorm, SwiGLU and integer attention on the VPU model, +1.80% against the all-exact dataflow) and removes one part; the rest stays as frozen.
300 windows of 256 tokens (76,200 scored tokens), baseline R0 = the all-exact dataflow of the firmware, perplexity 22.846. "vs R1" is the change against the frozen design, which is the contribution of the part.
The standard error is paired: the per-window mean nll difference to R1 over the same 300 windows (tokens inside a window are correlated, so the window is the sample); a change is "significant" when it exceeds twice its error.
Tools: `ablate_ppl.py --variants loo+loo_app+loo_in+loo_gain`, `calib_static_gain.py`, `loo_report.py` (tables), results in `tools/data/llama32_1b/ppl/q66_loo300/` (not tracked).

| Row | Removed variant | Perplexity | vs R0 (%) | vs R1 (%) | +-SE (%) | Significant |
|---|---|---|---|---|---|---|
| R1 | frozen design | 23.256 | +1.80 | 0 | | |
| 1a | mantissa fit: one linear segment instead of two in the ln unit (softmax) | 23.380 | +2.34 | +0.53 | 0.16 | yes |
| 2a | rounded shifts: floor at all four sites | 23.301 | +1.99 | +0.19 | 0.16 | no |
| 3b | row gain: one static exponent per layer (5th percentile over calibration windows; the median reads +1.61 +- 0.19%, see below) | 23.289 | +1.94 | +0.14 | 0.15 | no |
| 4a | 12-bit codes: RMSNorm output 8 bit (Q4.4) | 24.039 | +5.22 | +3.37 | 0.19 | yes |
| 4b | 12-bit codes: SwiGLU output 8 bit | 23.645 | +3.50 | +1.67 | 0.17 | yes |
| 4c | 12-bit codes: both | 24.488 | +7.19 | +5.30 | 0.21 | yes |
| 5b | 12-bit silu: 8-bit silu | 24.323 | +6.47 | +4.59 | 0.20 | yes |
| 6 | reciprocal-sqrt unit: ideal ln/exp route, 4 fractional bits (`rlnf4`) | 23.420 | +2.51 | +0.71 | 0.17 | yes |
| 7 | masked-tile skip off | 23.308 | +2.02 | +0.22 | 0.13 | no |
| R2 | all of the above removed together | 35.994 | +57.55 | +54.77 | 0.58 | yes |

Appendix rows:

| Row | Variant | Perplexity | vs R1 (%) | +-SE (%) | Significant |
|---|---|---|---|---|---|
| 2b | mean shift floor (RMSNorm) | 23.273 | +0.07 | 0.15 | no |
| 2c | RMSNorm apply floor | 23.275 | +0.08 | 0.15 | no |
| 2d | silu floor | 23.263 | +0.03 | 0.13 | no |
| 2e | SwiGLU apply floor | 23.237 | -0.08 | 0.14 | no |
| 5a | wide silu (no truncation), sufficiency check | 23.257 | +0.00 | 0.13 | no |

Definitions. 1a: `ln_segments=1` softmax table only (`--alt seg1=tables_hw_ln_segments1.npz`; only its `ln16` is used, the knobs stay those of the frozen design): 17% of the entries change, by at most one Q4.4 LSB; `rsq_unit` does not use the fitted logarithm, so RMSNorm is unaffected.
2: round-half-up replaced by floor in the RMSNorm mean shift, the RMSNorm apply shift, the silu `(x * sigma + 2) >> 2` and the SwiGLU apply shift. 3b: the gain exponent of every row of a layer is a low percentile
(floored) of the dynamic exponent over 100 calibration windows (windows 300 to 399 of the WikiText-2 test split, the evaluation set is windows 0 to 299, so they do not overlap; both come from the test split because the
train split is not in the tree). The percentile is a design choice, so three were run (next table) and the smallest cost is the one reported, the conservative contribution of the dynamic gain. 4: `rms_out_frac=4, rms_out_bits=8` and `sw_out_bits=8`. 5b: `sw_scratch_bits=8` (12 in the frozen design); 5a: no truncation.
6: the ideal ln/exp route (`rlnf4`: exact ln and exp, the log-domain value kept at 4 fractional bits, 12-bit output), so it is an optimistic version of what the shared ln / exp unit could do; the real route
can only be worse, and the contribution of the reciprocal-sqrt unit is at least this row. 7: `sm_tile_skip=False`.

Row 3b against the calibration percentile (same 300 windows, paired SE against R1; static exponents in `tools/data/llama32_1b/static_q66/`):

| Static exponent | Perplexity | vs R1 (%) | +-SE (%) | Significant |
|---|---|---|---|---|
| median | 23.631 | +1.61 | 0.19 | yes |
| 5th percentile | 23.289 | +0.14 | 0.15 | no |
| per-layer minimum | 23.303 | +0.20 | 0.14 | no |

The median saturates the rows whose own exponent is below it; a low percentile saturates rarely and costs resolution that this model does not need. The dynamic row gain is therefore not measurable in perplexity against a
well-chosen static exponent on this model and these windows. What it buys is not needing the calibration: the exponent here comes from windows of the same text distribution as the evaluation, and a static exponent
calibrated on other data, or a model with heavier tails, saturates rows (the operator-level study above: a static gain is worse than none at the median).

Reading the table:
- Not measurable at this sample: the dynamic row gain against a static exponent at the 5th percentile (+0.14 +- 0.15%), the rounded shifts (+0.19 +- 0.16%), the tile skip at 256 tokens (+0.22 +- 0.13%) and the sufficiency of the 12-bit silu (5a, +0.00 +- 0.13%: 12 bits lose nothing against wide). The sample resolves about 0.3% (twice the error).
- Clear contributions: the 12-bit codes (+5.30% for both, RMSNorm +3.37% and SwiGLU +1.67%), the 12-bit silu against 8 bit (+4.59%), the reciprocal-sqrt unit against the ideal ln/exp route (+0.71% or more), and the two-segment mantissa fit (+0.53 +- 0.16%).
- The mantissa fit is borderline: the same row read -0.03 +- 0.17% in the Q5.7 round of this study (the softmax table is the same; only R1 differs). A swing of about 3 errors between two rounds shows how weak a single 2-error call is; treat its contribution as between zero and about 0.5%.
- Rounding at the individual sites is invisible in perplexity at 12 bits (2b to 2e within +-0.1%). At the operator level (`rms_round_check.py`, random heavy-tailed rows of 2048 codes; measured on the Q5.7 code) rounding lowers the RMS error of the RMSNorm code by 20% and removes a floor bias of -0.43 LSB.
- The masked-tile skip does not matter at 256 tokens and matters a lot at long context: on 4 windows of 2048 tokens (8,184 scored tokens) the frozen design reads +2.07 +- 0.39% against R0 (15.108) and without the skip +30.01 +- 1.95%. Without it every tile whose valid keys are all clipped at -128 contributes `exp(-8)` instead of
  about 0, and the number of such tiles grows with the context.

Interaction. R2 is +54.77% against R1, 4.7 times the sum of the single removals (+11.68%: 1a, 2a, 3b at the 5th percentile, 4c, 5b, 6, 7), well above the 1.5 threshold, so the parts are not additive. The leave-one-in rows (R2 with one part restored,
the static gain recalibrated where the code width changes) show where the interaction is:

| Row | Perplexity | vs R1 (%) | gain over R2 (%) | +-SE (%) |
|---|---|---|---|---|
| R2 all parts removed | 35.994 | +54.77 | 0 | |
| + 1a mantissa fit | 34.665 | +49.05 | -3.69 | 0.24 |
| + 2a rounded shifts | 27.102 | +16.54 | -24.70 | 0.56 |
| + 3b dynamic row gain | 35.059 | +50.75 | -2.60 | 0.32 |
| + 4 12-bit codes | 30.147 | +29.63 | -16.24 | 0.34 |
| + 5b 12-bit silu | 28.271 | +21.56 | -21.46 | 0.50 |
| + 6 reciprocal-sqrt unit | 35.224 | +51.46 | -2.14 | 0.25 |
| + 7 tile skip | 34.589 | +48.73 | -3.90 | 0.23 |

Rounded shifts and wide codes are complements: with 12-bit codes and a 12-bit silu the floor bias is under a tenth of a code step and costs little (2a: +0.19%), but with 8-bit codes and an 8-bit silu the same floors
are worth 24.7% (restoring them is the largest single gain from R2). So the leave-one-out cost of the rounded shifts understates what they protect; the thesis table should give both views.
Caveats: R2 is a design nobody would build (it does not depend on the output code: its RMSNorm code is forced to Q4.4), the interaction rows were run once, and in the leave-one-in rows the restored static gain for the 12-bit row is the one calibrated under the frozen knobs.

### End-to-end check (firmware on the host model)

Run with the Q5.7 code (the check is of the chain, not of the code; with Q6.6 the 1B host build was rechecked on 2 windows, see the validation section).

The Llama firmware (`tr_tensor_lib`, 12-bit result codes read as sign-extended halfwords) compiled for the host with `-DTR_HOST_MODEL` (`host/tr_host_model.cpp`, golden models of `tr_math_model.hpp`) was run on the 36 windows of 256 tokens (254 scored tokens each, 9,144 in all; one `qrun` job per window, `ppl_host_worker.sh`) and compared per token with `fw_torch` (`tables_hw.npz`, whole path, on the GPU).

| | perplexity | change vs exact (25.526) |
|---|---|---|
| `fw_torch` integer model, whole path | 26.148 | +2.44% |
| firmware on the host model | 26.148 | +2.44% |

Maximum per-token difference in nll over all 36 windows: 2.1e-13 (floating-point rounding; window 0: 5.7e-14). The chain Python = torch = C++ model = firmware therefore holds on the real model, and the RTL is bit-exact to the C++ model on the operator regressions.

Long context: 4 windows of 2048 tokens (8,184 scored tokens, baseline perplexity 15.108) give 15.413 (+2.01%) on both the `fw_torch` integer model and the host build, with a maximum per-token difference of 1.9e-13. The firmware's attention scratch (`TR_ATTN_MAX_SEQ`) is 1024 positions; the long windows use a host build with `make BUILD=build_long EXTRA=-DTR_ATTN_MAX_SEQ=2112` (about 2.5 hours per window on one cluster slot, `ppl_host_worker.sh` with `LLAMA_HOST`). The platform firmware itself is limited to 1024 positions unless that scratch (about 7 KB per 1024) is enlarged.

### Validation on Llama-3.2-3B and Llama-3.1-8B

The frozen design (`vpu_ops.HW`, `tables_hw.npz`, Q6.6 RMSNorm code) on two larger W8A8 checkpoints of the same recipe, with no change of any table, knob or rule: the only per-model inputs are the checkpoint, the static attention scales and the BOS K/V entries.
The first round of this validation (Q5.7 RMSNorm code) found the 8B RMSNorm cost; the diagnosis and the change it led to follow the tables.

Setup:
- Checkpoints (RedHat AI, SmoothQuant + GPTQ, int8 weights per output channel, dynamic per-token int8 activations, `lm_head` not quantized): `RedHatAI/Llama-3.2-3B-Instruct-quantized.w8a8` at revision `505dad2e5ceed6c787249c634a05f2d6cf8ad9e4`, and `RedHatAI/Meta-Llama-3.1-8B-Instruct-quantized.w8a8` at `024e24cbe4153670f747383ea3265d0fb197c727` (files verified against the SHA-256 of the hub). The 1B numbers are those of the checkpoint used throughout this document; its revision was not recorded.
- Dimensions: 3B hidden 3072 (not a power of two), ffn 8192, 28 layers, 24 heads / 8 KV heads, head dim 128, tied head; 8B hidden 4096, ffn 14336, 32 layers, 32 / 8 heads, head dim 128, untied head (quantized per row like the tied one), RoPE factor 8. The image is made by `tools/scripts/llama_scale/export_image.py` from the checkpoint's `config.json`; it reproduces the 1B image byte for byte.
- Calibration: `calib_scales.py`, per-head `1.25 * max|.| / 127` of the post-RoPE q, k, v over 32 windows of 256 tokens (test-split windows 300..331, the evaluation set is windows 0..299) through the model's own all-exact dataflow, and the BOS K/V from the exact float path (no BOS code clipped; max |code| 75 (8B) and 64 (3B)). The 1B scales come from the short prompts of `gather_activations.py`, not from windows. The calibration does not depend on the RMSNorm code.
- Protocol: the same 300 windows of 256 tokens (76,200 scored tokens; the three tokenizers give identical ids on the whole test text, the 3B file only needs its `truncation` entry removed) and 4 windows of 2048 tokens, each model against its own R0 (all-exact firmware dataflow with float attention, W8A8 weights). Paired standard error over windows. The 8B does not fit the 8 GB card, so `fw_torch.Model(stream=True)` runs layer-major with one layer on the device at a time and the head in vocabulary blocks (checked bit-identical to the resident model on 1B).

Per-operator and whole-path rows, change in perplexity against each model's R0 (+- paired SE):

| Row | Llama-3.2-1B | Llama-3.2-3B | Llama-3.1-8B |
|---|---|---|---|
| R0 perplexity | 22.846 | 16.832 | 11.332 |
| RMSNorm alone | +0.37 +- 0.11 | +0.63 +- 0.09 | +1.65 +- 0.13 |
| SwiGLU alone | +0.96 +- 0.12 | +0.63 +- 0.09 | +0.80 +- 0.10 |
| softmax attention alone | +0.22 +- 0.10 | +0.28 +- 0.08 | +0.04 +- 0.09 (not significant) |
| RMSNorm + SwiGLU (float attention) | +1.25 +- 0.13 | +1.39 +- 0.10 | +1.99 +- 0.14 |
| RMSNorm + attention | +0.78 +- 0.12 | +0.95 +- 0.09 | +1.61 +- 0.13 |
| SwiGLU + attention | +1.45 +- 0.12 | +0.86 +- 0.10 | +0.85 +- 0.11 |
| **whole path** | **+1.80 +- 0.13** | **+1.61 +- 0.12** | **+2.44 +- 0.14** |

(%, 300 windows of 256 tokens; `scale_report.py`, results in `tools/data/<model>/ppl/q66_<size>_300/`. The older 36-window values elsewhere in this document are not comparable.)

Long context, 4 windows of 2048 tokens (8,184 scored tokens), change against R0:

| | R0 perplexity | frozen design | masked-tile skip off |
|---|---|---|---|
| Llama-3.2-1B | 15.108 | +2.07 +- 0.39% | +30.01 +- 1.95% |
| Llama-3.2-3B | 11.625 | +1.60 +- 0.54% | +70.33 +- 2.36% |
| Llama-3.1-8B | 8.422 | +2.38 +- 0.38% | +62.46 +- 3.68% |

Reading:
- All three models are inside the +3% target of the ROADMAP, at 256 and at 2048 tokens. No per-model tuning was done.
- The 8B is still the highest: its RMSNorm alone costs +1.65% against +0.37% (1B) and +0.63% (3B); SwiGLU is flat (+0.96, +0.63, +0.80%) and the softmax stays under 0.3%. The remaining 8B RMSNorm cost is not clipping (Q6.6 clips at 32 x rms, the largest ratio seen is 50 but few rows exceed 32); it is the 12-bit resolution or the reciprocal-sqrt register, not isolated.
- The masked-tile skip is essential at every size (+30 to +70% without it at 2048 tokens).
- The effects add up roughly linearly (3B: 0.63 + 0.63 + 0.28 = 1.54 against 1.61; 8B: 1.65 + 0.80 + 0.04 = 2.49 against 2.44).

Firmware checks: at hidden 3072 (the first run of the non-power-of-two RMSNorm correction on a real model), the 3B image on the host build of the firmware (`llama_host`, `-DTR_HOST_MODEL`) against `fw_torch` on windows 0 to 3 of 256 tokens: maximum per-token difference in nll 6.0e-14 (run with the Q5.7 code; the correction does not depend on it). With the Q6.6 code, the 1B host build against `fw_torch` on windows 0 and 1: maximum difference 7.5e-14. The 8B was not run on the host build (about 2 hours per window).

Caveats:
- No fp16 reference for 3B and 8B (the original checkpoints are gated); the baseline is each model's own W8A8 dataflow. Published fp16 numbers on WikiText-2 are not comparable to these 256-token windows.
- R0 contains float32 attention and is not bit-reproducible across devices (CPU against GPU changes individual token losses, the mean nll by about 5e-4 on two windows); the hardware path is integer and is bit-exact. Rows of one model were all run on the same GPU.
- The calibration windows are from the test split (non-overlapping with the evaluation windows); the 1B scales were made differently, from prompts.
- The 2048-token rows are 4 windows; the paired SE is large for the tile-skip-off rows.

#### Diagnosis of the 8B RMSNorm cost (first round, Q5.7 code)

In the first round the 12-bit RMSNorm code was Q5.7 (+-16 x rms) and the whole path cost +2.08% (1B), +2.15% (3B) and +4.28% (8B), with RMSNorm alone at +0.55, +1.36 and +3.08% (8B per site: ln1 +0.34, ln2 +2.11, final norm +0.23%). This section finds the cause.

**Probe** (20 windows, R0 path): fraction of norm-input rows whose largest element exceeds 15.99 x rms, the clip of the 12-bit Q5.7 output code (+-16 before gamma). Mean over layers, ln1 / ln2: 1B 0.08 / 0.24, 3B 0.23 / 0.29, 8B 0.62 / 0.69 (largest ratio seen 30.8, 39.4, 50.5; bound sqrt(hidden) = 64 for hidden 4096). It follows the RMSNorm-alone cost (+0.55, +1.36, +3.08%). On the 8B the ln2 fraction is 0.84 to 0.95 in layers 24 to 31.

**Per layer** (8B, hardware RMSNorm at one norm, rest exact, change in perplexity vs R0, 300 windows): almost every layer is within +-0.15% at both norms. The exceptions are the last two ln2 norms, layer 30 +0.41% and layer 31 +0.79%, and ln1 of layers 29 and 31 (+0.17, +0.13%). The cost is therefore mostly spread over all layers (sum of the single-layer rows is well below the all-layers +2.11% at ln2), with the final layers the largest contributors.

**Wider output code** (`rms_out_frac` 6 = Q6.6 clips at +-32, 5 = Q7.5 at +-64; same 12 bits, same tables), change in perplexity vs each model's own R0, 300 windows, paired SE about 0.1 to 0.17:

| Model | RMSNorm alone Q5.7 (first round) | Q6.6 | Q7.5 | Whole path Q5.7 | Q6.6 | Q7.5 |
|---|---|---|---|---|---|---|
| 8B | +3.12 | +1.68 | +1.36 | +4.32 | +2.47 | +2.28 |
| 3B | +1.38 | +0.64 | +0.77 | +2.17 | +1.63 | +1.50 |
| 1B | +0.57 | +0.39 | +0.34 | +2.11 | +1.82 | +1.98 |

(The 8B R0 baseline differs by about 0.04 points from the main table, the float32 attention again.) Q6.6 helps all three and costs resolution only at the small end; Q7.5 gains a little more on 8B, loses on 3B and on the 1B whole path. Q6.6 is the candidate. The remaining 8B cost of RMSNorm (+1.7%) is not clipping at +-32 for most rows, so part of it is the 12-bit resolution or the reciprocal-sqrt register; not isolated.

**The change.** The 12-bit RMSNorm output code is now Q6.6 (range +-32 x rms). Q6.6 helps all three models, Q7.5 gains a little more on the 8B but loses on the 3B and on the 1B whole path. The output position is a constant everywhere, no table or datapath change:
- RTL (`tr-vpu_rtl` `353d5e4`): `vecmul_out_cast` parameter `RMS_SHIFT` 5 to 6 (= FRAC_W + INV_BITS + 4 - 6); the standalone `tr_rmsnorm` and the divider-based `ibert_rmsnorm` baseline moved to Q6.6 too, so the operator comparison stays at equal precision. Synthesis: no area or timing change (`synthesis-results.md`).
- C++ model: `RMS2_OUT_FRAC` 6 in `emulation/tr_math_model.hpp` (the divider baseline has its own `IBERT_RMSNORM_OUT_FRAC`).
- Firmware: decode factor 1/64 in `_rms` of `tr_llama.c`.
- Python golden: `rms_out_frac=6` in `vpu_ops.HW`; `tables_hw.npz` regenerated (only the knob differs); the test vectors regenerated.
Checks: all 14 Xcelium regressions bit-exact, the 8 host firmware tests, and the 1B host firmware against `fw_torch` (above). All perplexity tables in this document that describe the frozen design use the Q6.6 code; the static-gain calibrations were redone with it.

Reproducing (from the repository root): `export_image.py export --ckpt <dir> --out <fw>`, `calib_scales.py --fw <fw> --tables tools/data/llama32_1b/golden/tables_hw.npz --windows tools/data/llama32_1b/ppl/windows_cal100.npy --n 32 --out scales.npz [--stream]`, `export_image.py patch --out <fw> --scales scales.npz`, `ablate_ppl.py --variants core [--stream]` on `windows_300.npy` and `--variants skip2048` on `windows_2048.npy`, then `scale_report.py`. Diagnosis: `probe_rms.py <fw> <tables> <windows> <n> <out.json> [device] [--stream]`, `ablate_ppl.py --variants ln2layers|ln1layers|rmsrange` (run with the Q5.7 tables, i.e. `tables_hw.npz` before commit `8205d34`; the `rmsrange` rows set the code width per row). Image hashes (SHA-256 of `model.bin`): 3B `5a78ea37...5198` (server and PC identical), 8B `4440332c...8bf5` (PC). Data: `tools/data/llama32_3b/`, `tools/data/llama31_8b/` (`ppl/`, `scales.npz`), 1B rows in `tools/data/llama32_1b/ppl/`.

### ln-to-exp interface precision (Q4.4 against Q4.6)

Softmax is the only operator that passes a value from the logarithm unit to the exponential: per 8-key tile, z = sat8(max + ln S), then exp(x - z). The ln unit computes at 6 fractional bits
(`ln_unified_bits` 6, 10-bit output) and its result is rounded to Q4.4 before the post-ln stage and the exponential. RMSNorm (`rsq_unit`) and SwiGLU (sigma table) do not cross this interface.
Decision D8 kept Q4.4; this section measures what a Q4.6 interface would change. No earlier perplexity result of this comparison exists in the repository (the Q4.4 against Q4.6 syntheses of the
paper-era VPU are an area study, and the Q4.6 rows in the paper-era GELU study are idealized operator errors), so everything below was run for this section. Model only; nothing was built.

**The Q4.6 variant** (`tables_hw_sm_q46.npz`, `export_tables_sm_q46.py`; `fw_torch.py` knob `sm_z_frac = 6`). Identical to the frozen design except at the interface: pass 1 still sums the Q4.4 exponentials of the
Q4.4 score codes (x - max); the ln table keeps the unit's native Q4.6 output (the frozen table rounded back by two bits, which the export script checks); z = sat10(4 max + ln S) is held in Q4.6, a 10-bit
signed value with the same real range (-8 to +8) as the int8 Q4.4 z; the exponential's input 4x - z is formed and saturated at 10 bits and evaluated at FRAC_W = 6 (`raw6`, the same backbone model at 6 fractional
bits), p = raw6 >> 6 (Q0.8 as before); the CPU log-sum-exp runs on Q4.6 offsets with EXP64[d] = round(65536 exp(-d/64)), d = 0..1023, and rounds ln to 6 fractional bits. The tile skip, RMSNorm
(Q6.6 code), SwiGLU, and the attention scale handling are the frozen ones. `tables_hw.npz` is untouched; the frozen path still reproduces the saved whole-path nll to 4e-15, and the variant's attention matches
an independent numpy implementation of the tile exactly (`sm_q46_check.py`).

**Perplexity** (change against each model's own all-exact dataflow R0, paired SE over windows, `sm_q46_report.py`; windows 0..299 of 256 tokens unless stated). Rows a and c are the frozen design (c reproduces the +1.80% of the leave-one-out as a setup check).

| Model, windows | a: attention alone, Q4.4 | b: attention alone, Q4.6 | c: whole path, Q4.4 | d: whole path, Q4.6 | b - a | d - c |
|---|---|---|---|---|---|---|
| Llama-3.2-1B, 300 x 256 (R0 22.846) | +0.22 +- 0.10 | +0.20 +- 0.10 | +1.80 +- 0.13 | +1.77 +- 0.13 | -0.018 +- 0.107 (no) | -0.023 +- 0.147 (no) |
| Llama-3.2-1B, 4 x 2048 (R0 15.108) | +0.55 +- 0.22 | +0.44 +- 0.32 | +2.07 +- 0.39 | +2.37 +- 0.46 | -0.114 +- 0.180 (no) | **+0.286 +- 0.105 (yes, worse)** |
| Llama-3.2-3B, 300 x 256 (R0 16.832) | +0.28 +- 0.08 | +0.46 +- 0.07 | +1.61 +- 0.12 | +1.71 +- 0.11 | **+0.184 +- 0.083 (yes, worse)** | +0.098 +- 0.135 (no) |
| Llama-3.1-8B, 300 x 256 (R0 11.332) | +0.04 +- 0.09 | -0.02 +- 0.08 | +2.44 +- 0.14 | +2.28 +- 0.15 | -0.063 +- 0.088 (no) | -0.158 +- 0.145 (no) |

(%; "no" = within twice the paired SE; the 2048-token rows are 4 windows, so their SE is a rough one.) The two figures asked for, on the 1B at 256 tokens: **b - a = -0.018 +- 0.107%** and **d - c = -0.023 +- 0.147%**, neither significant.

Reading:
- Q4.6 buys nothing measurable. Of the eight paired differences, six are within two errors and scatter on both sides of zero (-0.16 to +0.18%). Two exceed two errors and both are in the direction of Q4.6 being worse (1B whole path at 2048 tokens, +0.29%; 3B attention alone, +0.18%); with eight comparisons two hits near 2.2 to 2.7 errors are not strong evidence of a harm, but there is no evidence of a benefit.
- The most a Q4.6 interface could be gaining at 256 tokens is bounded by the errors: on the whole path about 0.3% (1B), 0.4% (8B) and 0.2% (3B) of perplexity at the 2-error level. That is the size of the loss accepted by keeping Q4.4: at most a few tenths of a percent, and probably zero.
- Operator level (1,500 attention-like tiles of the golden package, against exact softmax and log-sum-exp): the tile probabilities improve (mean |error| 0.90 to 0.63 Q0.8 LSB, rms 1.63 to 1.16), but z does not (mean |error| 0.0215 to 0.0232 nat, bias -0.015 to -0.023), and the probabilities of the Q4.6 tile sum to 258.9 against 256 (Q4.4: 253.8), a bias of the opposite sign. The tile-level gain is below what the Q4.4 score codes, the Q0.8 probabilities and the Q0.16 rescale factors already limit downstream, which is why it does not reach the perplexity (an interpretation, not separately tested).

**Area.** The "about 6.2k" of decision D8 is the cell-area difference of `u_backbone` (9,508 to 15,686 = +6,179) between the Q4.4 and Q4.6 runs of the paper-era `tr_nonlinear_vpu` synthesis (TR-PTQ tag `tr-vpu_synthesis-ISCAS-20261013`,
`reports/tr_nonlinear_vpu/synthesis_q4.4` and `synthesis_q4.6`, commit 87f94d0 of 2026-09-24). It comes from the ISCAS format sweep, a whole-VPU change of FRAC_W from 4 to 6 in that design (eight ln lanes, the GELU alpha stabilizer): the same runs show the
whole VPU growing from 41,710 to 62,024 (+20.3k), with `u_alpha` +3.2k, `u_mac` +4.6k, `u_vecmul` +4.5k, `u_post_ln` +0.9k, `u_sub` +0.4k, and each of the eight ln lanes from about 0.52k to 1.05k. No estimate of the interface alone (round-back,
z register, exponential input width in the 8 lanes) exists, and none was synthesized for this section; the +6.2k belongs to a different, wider change in an older design and should be quoted as such, not as the cost of this variant.

Commands (repository root; result directories `tools/data/<model>/ppl/sm_*` are not tracked):
```
python3 tools/scripts/llama32_1b/export_tables_sm_q46.py                                   # tables_hw_sm_q46.npz
python3 tools/scripts/llama32_1b/sm_q46_check.py                                           # checks and operator-level errors
python3 tools/scripts/llama32_1b/ablate_ppl.py --fw <fw> --tables <tables_hw.npz | tables_hw_sm_q46.npz> --windows <windows_300.npy | windows_2048.npy> \
    --out <dir> --device cuda --variants smq [--n 300] [--stream]                           # R0, attention alone, whole path; once per table
python3 tools/scripts/llama32_1b/sm_q46_report.py "<label>=<dir_q44>,<dir_q46>" ...        # the tables above
```

## Evidence limits

- The operator-level study (first sections) used 4 short prompts and an 80-token attention check. The Einstein prompt is borderline (even exact silu
  flips between two tokens), so token matches there are noisy. Perplexity on WikiText-2 windows replaced it for every later decision.
- An early RMSNorm evaluation used layer 0's gamma for every layer, which made the int8 output clip look dominant;
  with each layer's gamma the clip is worth about 2 pt and the dynamic output shift is unnecessary. All numbers above
  use the corrected evaluation.
- `RECOMMENDED` is about 0.005 below an earlier, more expensive bundle (0.9687 against 0.9741): the price of one
  shared ln unit and no dynamic RMSNorm shift.
- Perplexity is on 256-token windows (300) and 2048-token windows (4) of the WikiText-2 test split, against each model's own W8A8 dataflow; there is no full-test-set run and no fp16 baseline for 3B and 8B.
