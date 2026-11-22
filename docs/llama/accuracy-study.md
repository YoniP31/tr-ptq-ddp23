# Llama on the VPU: accuracy study of the frozen design

Scope: the accuracy of the frozen design (RTL `353d5e4`, Q6.6 RMSNorm output code) on Llama-3.2-1B, Llama-3.2-3B and Llama-3.1-8B: what each part contributes, the validation on the larger models, the output range of the RMSNorm code and the precision of the ln-to-exp interface. Audience: researchers and anyone who wants to re-run or extend the study.
Status: complete. The commands are in [reproduce](reproduce.md). The development of the design (operator-level study, first perplexity readings, knob and table-size sweeps, candidate configurations) is not kept here; it is in the git history up to commit `62fd2df`.

## Result

Whole path (RMSNorm, SwiGLU and softmax attention on the VPU model) against each model's own all-exact W8A8 dataflow, change in perplexity:

| | Llama-3.2-1B | Llama-3.2-3B | Llama-3.1-8B |
|---|---|---|---|
| 300 windows of 256 tokens | +1.80% | +1.61% | +2.44% |
| 4 windows of 2048 tokens | +2.07% | +1.60% | +2.38% |

All three are inside the +3% target. One design, no per-model tuning.

## Method

- **Protocol.** WikiText-2 test split, windows of 256 tokens (BOS first; the token after BOS is not scored): 300 windows (windows 0 to 299, 76,200 scored tokens) and 4 windows of 2048 tokens (8,184 scored tokens). Calibration windows come from the same split and do not overlap with the evaluation windows.
- **Reference.** R0 is the all-exact dataflow of the firmware: int8 matmuls and LM head, BOS key/value entries from the image, float32 attention. Every model is measured against its own R0 (1B 22.846, 3B 16.832, 8B 11.332 at 256 tokens). There is no fp16 reference for 3B and 8B.
- **Model.** `tools/models/fw_torch.py` is the firmware dataflow as batched PyTorch. It is bit-identical to the per-token model `fw_model.py` on the CPU, and on the GPU the window-0 nll matches the host build of the firmware to 7e-14. Every operator can be switched to its exact float counterpart or to a single-effect probe (`ablate_ppl.py`), so each approximation is measured alone against R0.
- **Error.** The standard error is paired: the per-window mean nll difference between two variants over the same windows (tokens inside a window are correlated, so the window is the sample). A change is significant when it exceeds twice its error; 300 windows resolve about 0.3%.

## The model of the frozen design (`vpu_ops.HW`)

`tools/models/vpu_ops.py` `HW` is the knob-driven integer definition of the hardware (the knob set it derives from is named `RECOMMENDED` in the file). Softmax: the shared ln unit with a two-segment piecewise-linear mantissa fit. RMSNorm: reciprocal-sqrt unit (`rsq_inv_mk`) fed by the rounded mean `mk` that the ln lane already receives, so it shares the ln unit's leading-one finder and normalizer: `mk = 2^k (1 + f)`, table of 2 x 32 12-bit entries indexed by `k & 1` and the top 5 bits of `f` (entries below 2, one integer bit), one shift, one half-up rounding, cap 4095; Q6.6 output code (12 bits, range +-32 x rms; `RMS_SHIFT` 6 in `vecmul_out_cast`, `RMS2_OUT_FRAC` 6 in `emulation/tr_math_model.hpp`, decode factor 1/64 in `_rms` of `tr_llama.c`, `rms_out_frac=6` in `HW`). SwiGLU: 64-entry symmetric sigma table on `|x| >> 1` (negative codes: 64 - entry; 7-bit entries 0..64), row gain chosen for the 12-bit range and capped at e <= 10, 12-bit output code. Tables: `export_tables.py hw` gives `tables_hw.npz`. `fw_torch.py` and `fw_model.py` give bit-identical logits (`test_fw_torch.py 12 hw`); the C++ golden model (`rmsnorm2`, `swiglu2` in TR-PTQ `emulation/`) matches on all generated rows. For typical rows (mean square of 64 codes^2 or more) the register is within about 1% of the ideal; it is coarser only for very small means (`mk` has 6 fractional bits; up to 9% for a mean around 8 to 16).

## Contribution of each part (leave-one-out)

Each row takes the frozen design (`tables_hw.npz`, RTL `353d5e4`: Q6.6 RMSNorm code; whole path: RMSNorm, SwiGLU and integer attention on the VPU model, +1.80% against the all-exact dataflow) and removes one part; the rest stays as frozen.
300 windows of 256 tokens (76,200 scored tokens), baseline R0 = the all-exact dataflow of the firmware, perplexity 22.846. "vs R1" is the change against the frozen design, which is the contribution of the part.
The standard error is paired: the per-window mean nll difference to R1 over the same 300 windows (tokens inside a window are correlated, so the window is the sample); a change is "significant" when it exceeds twice its error.
Results in `tools/data/llama32_1b/ppl/q66_loo300/` (not tracked).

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
calibrated on other data, or a model with heavier tails, saturates rows (a static gain at the median is worse than no gain).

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
are worth 24.7% (restoring them is the largest single gain from R2). So the leave-one-out cost of the rounded shifts understates what they protect; both views are needed.
Caveats: R2 is a design nobody would build (it does not depend on the output code: its RMSNorm code is forced to Q4.4), the interaction rows were run once, and in the leave-one-in rows the restored static gain for the 12-bit row is the one calibrated under the frozen knobs.

## End-to-end check (firmware on the host model)

Run with the Q5.7 code (the check is of the chain, not of the code; with Q6.6 the 1B host build was rechecked on 2 windows, see the validation section).

The Llama firmware (`tr_tensor_lib`, 12-bit result codes read as sign-extended halfwords) compiled for the host with `-DTR_HOST_MODEL` (`host/tr_host_model.cpp`, golden models of `tr_math_model.hpp`) was run on the 36 windows of 256 tokens (254 scored tokens each, 9,144 in all; one `qrun` job per window, `ppl_host_worker.sh`) and compared per token with `fw_torch` (`tables_hw.npz`, whole path, on the GPU).

| | perplexity | change vs exact (25.526) |
|---|---|---|
| `fw_torch` integer model, whole path | 26.148 | +2.44% |
| firmware on the host model | 26.148 | +2.44% |

Maximum per-token difference in nll over all 36 windows: 2.1e-13 (floating-point rounding; window 0: 5.7e-14). The chain Python = torch = C++ model = firmware therefore holds on the real model, and the RTL is bit-exact to the C++ model on the operator regressions.

Long context: 4 windows of 2048 tokens (8,184 scored tokens, baseline perplexity 15.108) give 15.413 (+2.01%) on both the `fw_torch` integer model and the host build, with a maximum per-token difference of 1.9e-13. The firmware's attention scratch (`TR_ATTN_MAX_SEQ`) is 1024 positions; the long windows use a host build with `make BUILD=build_long EXTRA=-DTR_ATTN_MAX_SEQ=2112` (about 2.5 hours per window on one cluster slot, `ppl_host_worker.sh` with `LLAMA_HOST`). The platform firmware itself is limited to 1024 positions unless that scratch (about 7 KB per 1024) is enlarged.

## Validation on Llama-3.2-3B and Llama-3.1-8B

The frozen design (`vpu_ops.HW`, `tables_hw.npz`, Q6.6 RMSNorm code) on two larger W8A8 checkpoints of the same recipe, with no change of any table, knob or rule: the only per-model inputs are the checkpoint, the static attention scales and the BOS K/V entries.
The RMSNorm cost of the 8B model and the choice of the output code are in the next section.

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

(%, 300 windows of 256 tokens; `scale_report.py`, results in `tools/data/<model>/ppl/q66_<size>_300/`.)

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

## Output range of the RMSNorm code

With a 12-bit RMSNorm output code at Q5.7 (range +-16 x rms) the whole path cost +2.08% (1B), +2.15% (3B) and +4.28% (8B), with RMSNorm alone at +0.55, +1.36 and +3.08% (8B per site: ln1 +0.34, ln2 +2.11, final norm +0.23%). The cause is the range of the normalized rows.

**Probe** (20 windows, R0 path): fraction of norm-input rows whose largest element exceeds 15.99 x rms, the clip of the Q5.7 code (+-16 before gamma). Mean over layers, ln1 / ln2: 1B 0.08 / 0.24, 3B 0.23 / 0.29, 8B 0.62 / 0.69 (largest ratio seen 30.8, 39.4, 50.5; bound sqrt(hidden) = 64 for hidden 4096). It follows the RMSNorm-alone cost (+0.55, +1.36, +3.08%). On the 8B the ln2 fraction is 0.84 to 0.95 in layers 24 to 31.

**Per layer** (8B, hardware RMSNorm at one norm, rest exact, change in perplexity vs R0, 300 windows): almost every layer is within +-0.15% at both norms. The exceptions are the last two ln2 norms, layer 30 +0.41% and layer 31 +0.79%, and ln1 of layers 29 and 31 (+0.17, +0.13%). The cost is mostly spread over all layers (the sum of the single-layer rows is well below the all-layers +2.11% at ln2), with the final layers the largest contributors.

**Wider output code** (`rms_out_frac` 6 = Q6.6 clips at +-32, 5 = Q7.5 at +-64; same 12 bits, same tables), change in perplexity vs each model's own R0, 300 windows, paired SE about 0.1 to 0.17:

| Model | RMSNorm alone Q5.7 | Q6.6 | Q7.5 | Whole path Q5.7 | Q6.6 | Q7.5 |
|---|---|---|---|---|---|---|
| 8B | +3.12 | +1.68 | +1.36 | +4.32 | +2.47 | +2.28 |
| 3B | +1.38 | +0.64 | +0.77 | +2.17 | +1.63 | +1.50 |
| 1B | +0.57 | +0.39 | +0.34 | +2.11 | +1.82 | +1.98 |

(The 8B R0 baseline differs by about 0.04 points from the main table, the float32 attention again. The Q5.7 columns were measured with the Q5.7 tables, `tables_hw.npz` before commit `8205d34`.) Q6.6 helps all three models and costs resolution only at the small end; Q7.5 gains a little more on 8B, loses on 3B and on the 1B whole path. The frozen code is Q6.6. The remaining 8B RMSNorm cost (+1.7%) is not clipping at +-32 for most rows, so part of it is the 12-bit resolution or the reciprocal-sqrt register; not isolated.

## ln-to-exp interface precision (Q4.4 against Q4.6)

Softmax is the only operator that passes a value from the logarithm unit to the exponential: per 8-key tile, z = sat8(max + ln S), then exp(x - z). The ln unit computes at 6 fractional bits
(`ln_unified_bits` 6, 10-bit output) and its result is rounded to Q4.4 before the post-ln stage and the exponential. RMSNorm (`rsq_unit`) and SwiGLU (sigma table) do not cross this interface.
The frozen design keeps Q4.4; this section measures what a Q4.6 interface would change. Model only; nothing was built.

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

## Limits

- Perplexity is on 256-token windows (300) and 2048-token windows (4) of the WikiText-2 test split, against each model's own W8A8 dataflow; there is no full-test-set run and no fp16 baseline for 3B and 8B.
- The operator-level and per-layer measures describe causes, not accuracy; every accuracy claim above rests on perplexity.
