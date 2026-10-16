# Llama-3.2-1B on the shared VPU datapath — summary for RTL/design

Audience: an RTL/design engineer who knows `tr_nonlinear_vpu` but not this investigation. Status: software-validated, no RTL changed.
Longer history and dead ends: `docs/llama_fpga_plan.md`.

## 1. Result

We took a production W8A8 INT8 Llama-3.2-1B (`RedHatAI/...quantized.w8a8`, its int8 Linear layers untouched, attention and
norms in float as in its own recipe) and replaced its three nonlinear operators — RMSNorm, SwiGLU (SiLU·up), attention softmax —
with bit-level models of the shared VPU datapath, one operator at a time and then together. As shipped they break the model;
with the changes below the 16-layer model tracks the exact one closely.

| 16-layer logit correlation vs fp16, mean of 4 prompts | corr | correct next token |
|---|---|---|
| exact operators (the production model) | 0.9938 | 4/4 |
| **all three on the shared datapath, RECOMMENDED** | **0.9687** | 4/4 |
| all three, FALLBACK (cheaper) | 0.9513 | 4/4 |
| (start of this work: all three as shipped) | ~0.21 (France prompt) | no |

Nearly all of the error came from a few causes in **shared** blocks (`tr_ln_alu`, the output/requantization stage), not from
per-operator logic. One `tr_ln_alu` change serves all three operators.

## 2. Software layout

```
tools/models/vpu_ops.py          THE REFERENCE. Knobs record + ln_unit() (one ln used by every operator) + rmsnorm() / swiglu() /
                                 attention(). Plain integer pipelines; each knob is visible where it is used. RECOMMENDED, FALLBACK.
tools/models/vpu_softmax_attn.py softmax_hw_ex_vec (N=8 tile, bit-exact vs the compiled model), attention_vpu (CPU-orchestrated tiles)
tools/models/llama32_1b.py       loaders, RoPE, linear_w8a8_hw, transformer_block_w8a8_hw(rmsnorm_impl=, swiglu_fn=, attn_fn=, capture=)
tools/scripts/llama32_1b/        gather_activations.py   capture real activations once (-> tools/data/llama32_1b/cache/acts.pkl)
                                 ablate.py               operator-level knob ablation, experiments T0..T11 (results in cache/ablation_out.txt)
                                 stage_ablation.py       rmsnorm|swiglu|attention: replace one pipeline stage by exact float (diagnosis)
                                 e2e_eval.py             16-layer check vs fp16; specs: exact | recommended | fallback | rms:/sw:/att:<knob=v,..>
                                 export_golden.py        golden vectors + tables -> tools/data/llama32_1b/golden/{recommended,fallback}.npz
tools/infra/tr_math_hw.py, tools/scripts/vpu_precision/tr_vpu_model.py   compiled / bit-true references (unchanged)
```
Method: production checkpoint as backbone, swap **one** operator at a time. Operator metric = relative RMSE on real captured activations
(RMSNorm: median over residual vectors with each layer's real gamma, BOS excluded; SwiGLU: median over (token, layer) rows of
silu(gate)·up excluding the 0.002% of elements with |gate|>7.94; attention: mean over layers, short / ~75-token prompts).

## 3. Changes, by shared block

Recommended value / fallback value. "Shared" = used by more than one operator.

| block | change | RECOMMENDED / FALLBACK | shared? |
|---|---|---|---|
| `tr_ln_alu` | Replace `yq=(k>>1)+(k>>3)+(k>>4)` (three floored shifts) and the single-line `log2(1+f)≈f` by a piecewise-linear mantissa fit: segment from the top mantissa bit(s); `yq=(aq·L·2^B + A_s·fk + B_s·2^B + 2^(c-1))>>c` (fk = mantissa fraction, A_s/B_s/L = slope/intercept/ln2 at c fractional bits). **One unit for all operators**: BITS=B; an operator with fewer fractional bits feeds `xq<<(B-op_bits)` and rounds the result back. Output width B+4. | 2 segments, B=6, c=8 / 1 segment, B=5, c=6 | **shared** (RMSNorm, SwiGLU, softmax SM_P3) |
| exp ALU / alpha | SwiGLU sigmoid chain (alpha→exp→+1→ln→exp) at a wider fractional width, mode-selected; anchors (8×Q0.8) and flat-alpha mode unchanged. RMSNorm keeps 4 extra fractional bits of the raw exp product for `inv_rms`. | FRAC_W 6 / 5 (other operators stay at 4) | shared (mode bit) |
| sum / MAC path | RMSNorm: `LOG2_N` register; mean shift `S>>(FRAC_W+LOG2_N-k)` with +half rounding; rounded halving; `W_MAC=16` saturation unchanged (worst case 13 bits). | k=2 / k=1 | RMSNorm only |
| output stage | RMSNorm: fixed Q4.4 output, rounded shift (`FRAC_W+4`). SwiGLU: product kept wide, **one** rounded requantization with a per-token gain `e`: `y=(prod+half)>>(FRAC_W+4-e)`, int8 saturate, `e=floor(log2(127·2^(FRAC_W+4)/max|prod|))`, e∈[-8,12]. | — | SwiGLU only (variable shifter + row max). `scratch_a` is only N=8 lanes × W bits, so the row max cannot be held there: realize the gain by **online rescale** (recommended, one chain pass: 8-lane groups written at the running gain, earlier int8 outputs right-shifted when the running max lowers it; ~3.2 events/row, ~0.4× row length re-shifted) or by a **two-pass** run of CMD=5+CMD=6 per 8-group (+1.0 chain executions, bit-identical to `dynamic`). |
| `scratch_a` | SwiGLU `silu(x)` intermediate stored wide instead of quantized to int8 (full width 8+FRAC_W). | 12 bits / 10 bits | shared memory, SwiGLU uses it |
| softmax tile | Tile primitive unchanged except its `ln`. Expose the tile's `z=max+ln(S)` (int8; = SM_P4 `sub_val2`). Firmware: int32 row max → Q4.4 requantize per head, skip tiles whose valid keys are all −128, logsumexp over tile `z`, rescale, P·V. | — | `z` register only; rest is firmware |
| control | Mode bit per new behaviour; existing opcodes (GELU etc.) stay bit-exact. | | |

Suggested realization of the SwiGLU row max (not tested as hardware): run the elementwise unit twice — pass 1 only tracks `max|prod|`,
pass 2 requantizes — so no wide buffer for the 8192-wide row is needed.

## 4. Accuracy

Operator level (real activations; floor = int8 quantization alone):

| operator | as shipped | RECOMMENDED | FALLBACK | floor |
|---|---|---|---|---|
| RMSNorm (rel-RMSE) | 14.70% | 5.60% | 5.60% | 3.7% |
| SwiGLU (row-median) | 34.3% (compiled model 33.1%) | 10.18% | 11.93% | ~4.8% (element-wise) |
| attention, short / long prompts | 13.14% / 11.13% | 6.04% / 6.01% | 6.42% / 6.80% | ~5.0% / 5.4% (int8 Q/K/V) |

End to end, **one operator replaced, others exact** (mean corr of 4 prompts, exact = 0.9938):

| operator | as shipped | new |
|---|---|---|
| RMSNorm | 0.8673 (3/4 tokens) | 0.984 (earlier bundle; minimal sets in §5) |
| SwiGLU | **0.5095 (0/4 tokens)** | 0.9836 (4/4) |
| attention | 0.9910 | 0.9933 |

The three errors roughly add (0.984, 0.984, 0.993 individually → 0.9687 together).

## 5. Change classification

**Cannot do without** (large effect, no cheap substitute)

| change | evidence |
|---|---|
| `tr_ln_alu` mantissa-fit upgrade (≥1 segment, true constants) | removing it: SwiGLU row-median +8.2 pt (10.2→18.4), attention +7.0/+5.1 pt (6.1→13.1 / 6.1→11.1). RMSNorm indifferent (±0.1 pt, e2e 0.9858 with the shipped ln). |
| Rounding in RMSNorm shifts (mean, halving, output) | alone 14.70→7.74%; removing from RECOMMENDED +2.1 pt; e2e −0.003. Costs one adder. |
| `LOG2_N` / N=2048 support in the sum path | structural (shipped path is N=8; a plain `S>>FRAC_W` floors small means to 0). |
| SwiGLU per-token output gain | removing: row-median +4.5 pt, energy-weighted 11.9→43.5% (saturation). A **static per-layer** gain is worse than none (23.7% vs 14.7% row-median). Cheap proxies fail: bound max\|silu\|·max\|up\| is 2.0 bits loose (median; 0–4.2 per row), a fixed offset +2 gives row-median 11.2% but energy-weighted 27% (clips energy-heavy rows), a row-class rule collapses. Online rescale reaches the same final gain as `dynamic` (≤1 int8 LSB), +0.7 pt operator-level (10.84 vs 10.18 row-median); starting at bound+4 gives 1.62 events/row, 0.38× re-shifts. E2E (4 prompts, mean corr / logit_rel_rmse / tokens): dynamic 0.9836 / – / 4/4; online 0.9814 / 0.207 / 4/4; online start=4 0.9818 / 0.207 / 4/4; bound+2 0.9667 / 0.352 / 4/4; none 0.9503 / 0.377 / 3/4. |
| SwiGLU wide silu intermediate (≥10–12 bits) | 8 bits: +4.6 pt; 10 bits: +0.6; 12 bits: ±0. |
| SwiGLU chain FRAC_W ≥ 5 | FRAC_W 4: +2.9 pt vs 6; 5: +0.6. |
| Softmax: expose `z`, CPU row-max + Q4.4 requant, clipped-tile skip | structural; tile skip invisible ≤80 keys but 4.1% vs 12.9% at 1024 keys (synthetic). |

**Knobs (area ↔ accuracy)**

| knob | effect (operator level) |
|---|---|
| `tr_ln_alu` segments 1 / 2 / 4 | SwiGLU 11.5 / 10.2 / 10.2; attention 6.45 / 6.13 / 6.08 (short). Take 2; 4 buys nothing. |
| unified `tr_ln_alu` BITS B = 4 / 5 / 6 / 7 / 8 | SwiGLU 13.2 / 10.6 / 10.2 / 10.2 / 10.3; RMSNorm 6.22 / 6.09 / 6.08 / 5.99 / 6.00; attention flat. **One unit at B=6 matches per-operator widths; B=5 costs +0.4 pt; B=4 +3 pt.** `ln` output of 9 bits is enough (checked at B=7). |
| ln constants c = float / 12 / 10 / 8 / 6 bits | no measurable change down to 6 bits. |
| SwiGLU chain FRAC_W 4 / 5 / 6 / 8 | 13.1 / 10.8 / 10.2 / 10.0 |
| `scratch_a` 14 / 12 / 10 / 8 bits | 10.20 / 10.18 / 10.82 / 14.76 |
| RMSNorm extra mean bits k = 0 / 1 / 2 / 3 | 6.22 / 6.09 / 6.08 / 5.99 (e2e: minimal sets in §6) |
| RMSNorm `inv_rms` extra bits 0 / 4 / 8 | 6.59 / 5.99 / 5.99 |
| softmax renormalize (one divide per row) | attention 6.13→5.44 (short), 6.05→5.72 (long). Not worth a divider. |

**Dropped (no benefit or harmful)**: RMSNorm dynamic output shift (operator 5.65% *without* vs 5.99% with; e2e 0.9847 without vs 0.9839 with),
static per-layer SwiGLU gain, static gate scale (`gate_shift`; lowered corr on all prompts), saturating cast (never triggers on real
data), larger exp anchor table, wider global FRAC_W or `W_MAC`, additive log constants, ln BITS above 6.

## 6. Ablation tables

RMSNorm attribution (operator-level %, shipped-like = floor shifts, narrow `inv_rms`, fixed Q4.4, k=0):

| add one to shipped | % | | leave one out of RECOMMENDED | % |
|---|---|---|---|---|
| shipped | 14.70 | | RECOMMENDED | 5.99 |
| + rounding | 7.74 | | − rounding | 8.09 |
| + ln 2-seg | 9.37 | | − ln fit | 6.09 |
| + k=3 | 11.19 | | − k (0) | 6.22 |
| + `inv_rms` 8 bits | 12.46 | | − `inv_rms` bits (0) | 6.59 |
| + dynamic output shift | 15.54 | | − dynamic shift | 5.65 |

(RECOMMENDED here is the earlier bundle with k=3, inv 8, dynamic shift; the current RECOMMENDED RMSNorm scores 5.60 in §4.)
End-to-end minimal RMSNorm sets, add to shipped (mean corr, tokens): + rounding 0.9444 (4/4); + `inv_rms` 4 bits 0.9742 (3/4);
+ k=1 0.9832 (3/4); earlier full bundle 0.9839 (4/4). Any ≥3-change subset reaches ≈0.98; the changes are largely redundant.

SwiGLU attribution (row-median / energy-weighted %):

| add one to shipped-like (ln shipped, FRAC_W 4, 8-bit silu, no gain) | | leave one out of RECOMMENDED | |
|---|---|---|---|
| shipped-like | 34.3 / 47.7 | RECOMMENDED | 10.2 / 12.0 |
| + ln 2-seg | 19.5 / 44.3 | − ln fit | 18.4 / 15.6 |
| + FRAC_W 6 | 23.5 / 45.1 | − FRAC_W (4) | 13.1 / 13.2 |
| + wide silu | 31.6 / 47.1 | − wide silu (8 bit) | 14.8 / 13.6 |
| + dynamic gain | 32.8 / 23.2 | − gain (none) | 14.7 / 43.5 |

Candidate configs (operator-level; RMSNorm % / SwiGLU row-median % / attention short-long %):
RECOMMENDED 5.60 / 10.18 / 6.04–6.01; FALLBACK 5.60 / 11.93 / 6.42–6.80; FALLBACK + 2-seg ln 5.81 / 10.91 / 6.32–6.67; FALLBACK + FRAC_W 6, B=6, k=2
5.57 / 11.86 / 6.50–6.70. **The 2-segment ln accounts for most of the gap between the two configs.**
End to end: RECOMMENDED 0.9687, FALLBACK 0.9513 (both 4/4 tokens).

## 7. Configs (`tools/models/vpu_ops.py`)

```
RECOMMENDED = Knobs(ln_mode="pwl", ln_segments=2, ln_coef_bits=8, ln_unified_bits=6, rms_k=2, rms_inv_bits=4, rms_dynamic_shift=False,
                    rms_round=True, sw_frac_w=6, sw_scratch_bits=12, sw_gain="dynamic", sm_renorm=False, sm_tile_skip=True)
FALLBACK    = Knobs(ln_mode="pwl", ln_segments=1, ln_coef_bits=6, ln_unified_bits=5, rms_k=1, rms_inv_bits=4, rms_dynamic_shift=False,
                    rms_round=True, sw_frac_w=5, sw_scratch_bits=10, sw_gain="dynamic", sm_renorm=False, sm_tile_skip=True)
```
RECOMMENDED = best accuracy with every must-have on and the cheap knobs near their knee. FALLBACK = the cheapest setting of each knob
that stays within ~1.7 pt (SwiGLU row-median) and 0.4-0.8 pt (attention) of it, ~0.017 corr lower end to end. The spec for the area decision is the knob table in §5.

## 8. Handoff (CUDA port)

The spec is `vpu_ops.py` read as pseudocode, plus three tables in the golden files: `exp_raw[256]` (`tr_exp_alu_product_raw`, d=−128..127),
`sigma[256]` (SwiGLU chain output per int8 gate code), `ln16[65536]` (softmax SM_P3 table). `golden/{recommended,fallback}.npz` hold
inputs and bit-exact outputs for `ln_unit` (per operand BITS), `rmsnorm` (real vectors + gamma), `swiglu` (int8 rows → `y_i8`, gain `e`),
the N=8 softmax tile (`probs` uint8, `z` int8) and `attention` (q,k,v → output); the knob set is stored as JSON inside each file.
Self-check: re-deriving every output from the stored inputs gives 0 mismatches. Parts kept in float on purpose: the cross-tile
logsumexp/rescale and P·V accumulation (controller side), RMSNorm gamma multiply, int8 linear layers (production checkpoint).
Gain-realization study: `tools/scripts/llama32_1b/swiglu_gain_study.py` (Knobs `sw_gain` modes `bound`/`bound_xmax`/`online`, `sw_gain_offset`, `sw_online_start`). Perplexity on full models is the port's job; this repo's end-to-end check is only 4 short prompts.

## 9. Open risks

- **Correction of an earlier result.** An earlier RMSNorm evaluation applied layer 0's gamma to every layer; that wrongly made the int8
  output clip look dominant (and a dynamic output shift essential). With each layer's real gamma the clip is worth ~2 pt and the dynamic
  shift is not needed. Superseded sections in `llama_fpga_plan.md` carry a correction note.
- The 2-segment `ln` constants are a float fit quantized to 6–8 bits in software only; not RTL-verified.
- SwiGLU's per-token gain needs a max over the full 8192-wide row. Software-validated realizations: two-pass (exact, 2× SwiGLU time) or online rescale (needs an int8 re-shift path over already-written outputs; ~0.4× row length extra traffic; −0.2 pt corr e2e). Static gain and bound-based gains do not work. Not RTL-verified. Study: `tools/scripts/llama32_1b/swiglu_gain_study.py`; Knobs `sw_gain` = bound / bound_xmax / online, `sw_gain_offset`, `sw_online_start`.
- Controller math (logsumexp, rescale, P·V) is modelled in float; an integer firmware version is unvalidated.
- Evidence base is 4 short prompts (plus an 80-token attention check); no perplexity. The Einstein prompt is borderline (even exact
  SiLU flips between `' '` and `' Germany'`), so token matches there are noisy.
- SwiGLU's metric excludes the 0.002% of gate elements beyond ±7.94 (they carry 87% of output energy); a per-layer gate scale did not
  improve end-to-end results, so they are left clipped.
- RECOMMENDED is ~0.005 corr below the earlier, more expensive bundle (0.9687 vs 0.9741 on the same 4 prompts): that is the price of
  one shared ln unit and no dynamic RMSNorm shift.
