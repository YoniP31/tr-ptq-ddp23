# Llama on the VPU: accuracy study

Scope: how the VPU changes were found and chosen. Audience: researchers and anyone who wants to re-run or extend the study.
Status: complete for 4 short prompts and operator-level data; no perplexity yet ([handoff](handoff.md)).

## Method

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

## Results

Operator level:

| Operator | As shipped | `RECOMMENDED` | `FALLBACK` | Floor |
|---|---|---|---|---|
| RMSNorm | 14.70% | 5.60% | 5.60% | 3.7% |
| SwiGLU (row median) | 34.3% (compiled model 33.1%) | 10.18% | 11.93% | about 4.8% |
| attention, short / long prompts | 13.14% / 11.13% | 6.04% / 6.01% | 6.42% / 6.80% | about 5.0% / 5.4% |

End to end, one operator replaced and the others exact (mean correlation of 4 prompts; exact = 0.9938):

| Operator | As shipped | New |
|---|---|---|
| RMSNorm | 0.8673 (3/4 tokens) | 0.984 |
| SwiGLU | 0.5095 (0/4 tokens) | 0.9836 (4/4) |
| attention | 0.9910 | 0.9933 |

The errors add roughly: all three together give 0.9687 (`RECOMMENDED`) and 0.9513 (`FALLBACK`), 4/4 tokens each.

## Change classification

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

## SwiGLU gain realization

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

## Ablations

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

## Configurations (`tools/models/vpu_ops.py`)

| | ln | RMSNorm | SwiGLU |
|---|---|---|---|
| `RECOMMENDED` | 2 segments, B = 6, 8-bit constants | k = 2, `inv_rms` +4 bits, rounded | 6 sigmoid bits, 12-bit scratch, dynamic gain, cap 10 |
| `FALLBACK` | 1 segment, B = 5, 6-bit constants | k = 1, `inv_rms` +4 bits, rounded | 5 sigmoid bits, 10-bit scratch, dynamic gain, cap 10 |

`FALLBACK` stays within about 1.7 pt (SwiGLU) and 0.4 to 0.8 pt (attention) of `RECOMMENDED`, 0.017 lower in
correlation; the two-segment ln accounts for most of the gap. `RECOMMENDED` is built in RTL; `FALLBACK` is not.

## Reproducing

Run from the repository root.

| Task | Command |
|---|---|
| capture real activations once | `python3 tools/scripts/llama32_1b/gather_activations.py` |
| operator-level ablation | `python3 tools/scripts/llama32_1b/ablate.py [T0 ... T12]` |
| stage ablation | `python3 tools/scripts/llama32_1b/stage_ablation.py rmsnorm\|swiglu\|attention` |
| end-to-end check | `python3 tools/scripts/llama32_1b/e2e_eval.py recommended fallback` (also `exact`, `rms:<knob=v,...>`, `sw:...`, `att:...`) |
| gain study | `python3 tools/scripts/llama32_1b/swiglu_gain_study.py` |
| golden vectors | `python3 tools/scripts/llama32_1b/export_golden.py` |

The activation cache (about 185 MB) and the checkpoints are git-ignored and regenerated or downloaded locally.

## Perplexity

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

## Evidence limits

- 4 short prompts and an 80-token attention check; no perplexity. The Einstein prompt is borderline (even exact silu
  flips between two tokens), so token matches there are noisy.
- An early RMSNorm evaluation used layer 0's gamma for every layer, which made the int8 output clip look dominant;
  with each layer's gamma the clip is worth about 2 pt and the dynamic output shift is unnecessary. All numbers above
  use the corrected evaluation.
- `RECOMMENDED` is about 0.005 below an earlier, more expensive bundle (0.9687 against 0.9741): the price of one
  shared ln unit and no dynamic RMSNorm shift.
