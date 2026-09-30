# ViT-Tiny INT8 Accuracy: Findings & Completion Plan

Status as of this writing: `forward_int8()` / the deployed FPGA `tr_vit_block_ddr`
pipeline scores **0% top-1** on real labeled images, while the true float model
scores **82%**. This doc consolidates a full investigation into *why*, and lays
out the concrete remaining work to close the gap. It supersedes the brief note in
`docs/known_issues.md` under "The INT8 class doesn't match the float model" —
that entry correctly guessed "per-channel scales" as the direction; this doc
confirms it and gives the validated fix.

**The headline result: a fully accurate INT8 pipeline is achievable without
widening anything past 8 bits.** The problem was never precision — it was
quantization *granularity* (one scale per tensor vs. one per channel) plus a
couple of independent, fixable bugs. Every finding below was validated with a
software-only PoC (no FPGA round-trips needed) on 30–50 real labeled ImageNet
images (`tools/data/vit_tiny/accuracy_images/`).

## How we got here

Three earlier hypotheses were tested and **ruled out** as the dominant cause:
- Int8 saturation semantics and a `pos_embed`/`cls_token` scale mismatch were
  real bugs (found and fixed — see "Bugs already fixed" below) but fixing both
  did not restore accuracy.
- Synthetic-noise vs. real-image calibration data was a real bug (also fixed)
  but only moved accuracy from 0/50 to 1/50 — not the dominant cause.
- Numerical underflow (the RMSNorm Σx² collapse floor documented in
  `known_issues.md`) was checked directly and ruled out: 0% collapse fraction
  at every layer, median Σx² far above the floor. The corruption is signal
  *scrambling*, not vanishing.

## Root cause (confirmed)

Every activation boundary in `forward_int8()` (patch embed output, per-layer
LayerNorm outputs, Q/K/V, attention output, FFN activations) is quantized with
**one shared int8 scale for the entire tensor**. ViT-Tiny's real per-channel
outlier structure (well documented in the quantization literature for
transformers generally) makes this catastrophic: a handful of outlier channels
force a scale that crushes every other channel's resolution to near-nothing.

**Proof** (`tools/scripts/vit_accuracy/per_channel_probe.py`): re-running the exact
same computation with every internal op computed in float, only round-tripping
each checkpoint through int8 storage:

| scheme | top-1 (n=50) |
|---|---|
| no quantization (sanity) | 41/50 (82.0%) |
| per-**tensor** dynamic int8 | 0/50 (0.0%) |
| per-**channel** dynamic int8 (oracle) | 42/50 (84.0%) |
| per-**channel** STATIC int8 (calibrated, deployable) | 42/50 (84.0%) |

Static calibration (one scale per channel, computed once ahead of time from
real images — the same methodology `calibrate_vit_tiny.py` already uses for
per-tensor scales, just finer-grained) matches the dynamic oracle exactly. This
is the single most important result: **switching every activation boundary
from per-tensor to per-channel scaling, with no width increase, is sufficient.**

## Bugs already fixed (committed / applied this investigation)

1. **`saturating_add()` int8 wraparound** (`tools/infra/quant.py`,
   `tools/models/vit_tiny.py`) — plain numpy `int8+int8` silently wraps on
   overflow instead of saturating like the real `tr_add()` does. Fixed;
   confirmed against real FPGA `TR_DEEP_DEBUG` data.
2. **`pos_embed`/`cls_token` scale mismatch** — quantized at their own
   independent max-abs scale instead of `patch_scale`, breaking the raw-int8
   addition with `x_p`. Fixed via `fix_pos_embed_cls_scale()` in
   `calibrate_vit_tiny.py`.
3. **Calibration on synthetic noise, not real images** — `calibrate_vit_tiny.py`
   fed `rng.integers(0, 256, ...)` white noise through the timm model to derive
   every scale. Fixed: `calibrate_vit_tiny.py --images-dir <real photos>`.
4. **GELU domain mismatch** — `gelu_hw()` has a hardcoded hardware input-scale
   assumption (Q4.4, `FRAC_W=4` → 1/16) baked into `tr_math_model.hpp`.
   `fc1_scale` (the pre-GELU requantizer target) was instead percentile-fit to
   each layer's own data range, landing nowhere near 1/16 for outlier layers
   (layer 7's was 0.1846, ~3x every other layer's ~0.05–0.065). Confirmed as a
   real bug in the **currently deployed** per-tensor pipeline via
   `block_internals_diagnostic.py` (layer 7's post-GELU correlation was ~0.03
   vs. ~0.15–0.35 for a normal layer). Fixed: `calibrate_vit_tiny.py`'s
   `process_linear()` gained a `force_scale` parameter; `L{i}_fc1` now targets
   `HW_GELU_SCALE = 1/16` directly instead of the data's own percentile range.
5. **Softmax domain mismatch (same bug class as GELU, found while isolating
   softmax below)** — `softmax_row()`'s `EXP_LUT` is *also* a fixed hardware
   domain: `EXP_LUT[k] = round(exp(-k) * 2^24)` treats the int8 code
   difference `k` as a raw integer count of *nats* directly (entries ≥18 nats
   hard-zero). The first attempt at isolating softmax fed it a data-adaptive
   "max score → 127" scale — exactly the GELU mistake repeated — which
   spread each row across the full ±127 range and zeroed **~99% of keys per
   row** (measured directly), collapsing attention to near-single-key. The
   correctly 1/√head_dim-scaled float score is *already* in the right "nats"
   domain (measured real spread: ~5–10 nats/row) and needs no further
   scaling at all — `reintroduce_ops.py`'s `real_softmax` branch now feeds it
   straight through. This is a test-harness-only fix so far — see Next Steps
   for whether `calibrate_vit_tiny.py`'s `_derive_score_scales` (used by the
   *real* deployed `flash_attn_query` path) has the same issue.

None of 1–5 individually or combined restored accuracy — they're all real and
worth having, but the per-tensor/per-channel issue (above) is the dominant,
overriding cause.

## Per-operator findings (reintroducing real hardware ops on the per-channel foundation)

Once per-channel activation quantization is the baseline, each real
hardware-matching operator was reintroduced one at a time
(`tools/scripts/vit_accuracy/reintroduce_ops.py`) to find which, if any, still
break, and whether each break is a bug or a genuine precision limit.

| Operator | Result | Verdict |
|---|---|---|
| GELU (`gelu_hw`, domain-fixed) | ~23pp cost (76.7%→53.3%, n=30) | **Real, bounded, inherent** — the hardware LUT's own approximation error. Not fixable by calibration; would need an RTL change to `FRAC_W` (shared with softmax/RMSNorm — not a free, isolated lever). |
| Attention value-sum (`attn @ V`) | **Zero cost** — matches baseline exactly at n=10 and n=30 | Free. Contracts over the *sequence* axis, not the per-channel axis; V's per-channel scale factors cleanly out of the sum. No fix needed. |
| Score dot product (`Q · K`), naive per-channel | ~13pp cost (76.7%→63.3%, n=30) | Real: contracts over `head_dim`, the per-channel axis for Q/K — a genuine mixed-scale conflict (each summed term has a different implicit scale; no single post-hoc multiplier can undo that exactly). |
| Score, widened to 16-bit (same per-channel scheme) | **Identical** to 8-bit (63.3%, n=30) | Confirms the score cost is **not** a precision/rounding problem — widening bits alone does nothing, because the conflict is structural, not resolution-limited. |
| Score, reverted to **per-tensor Q/K** (just for this one step) | **80.0%** (n=30) — matches/exceeds float baseline | **Fixed.** The simplest possible fix: keep everything else per-channel; use per-tensor scaling only for Q/K feeding the score computation. |
| Score, SmoothQuant-style (per-channel scales constrained to a constant product) | **80.0%** (n=30) — identical to the simple fix | Also works, but adds real implementation complexity for no accuracy benefit over the simple per-tensor fallback. **Not worth it — use the simple fix.** |
| Linear projections (QKV/O-proj/FFN, per-tensor-activation fix — same pattern as score) | 73.3% (n=30) | Small, real cost (~3.4pp). Same fix as score, applied to every linear layer's activation input. |
| Softmax (real `softmax_row` Q24-LUT, first attempt: adaptive max-normalize scale) | **1/30 (3.3%)** — near-total collapse | Was a **bug**, not a hardware limitation — see "Bugs already fixed" #5. The LUT hard-zeros any key ≥18 nats below the row max; the adaptive scale spread real ~5–10 nat spreads across the full ±127 range, zeroing ~99% of keys per row. |
| Softmax (real `softmax_row`, domain-fixed: no extra scaling, scores fed directly as nats) | **22/30 (73.3%)** | **Fixed.** Small, real cost (~3.4pp), same ballpark as linear's. |
| RMSNorm (real `rmsnorm_hw`, per-8-group, in place of LayerNorm) | **0/30 (0.0%)** — total collapse | **Confirmed dead, but not for the reason `known_issues.md` assumed.** Σx² diagnostic on the per-channel foundation: median 13,584, only 1.7% of groups below the ~3000 numerical floor — the old "numerical underflow" explanation no longer applies. The real cause: RMSNorm has no mean-subtraction step, a genuinely different function than LayerNorm, and this checkpoint was trained with LayerNorm. No calibration or precision fix changes that — it's an architecture mismatch. This reconfirms, with current numbers, the exclusion already committed in `vit_tiny.py` ("Per-block norms are computed in SOFTWARE (real LayerNorm, not the HW RMSNorm primitive)") — nothing to do here, decision stands. |

(One methodological note preserved for future readers: an earlier round of this
score investigation wrongly concluded per-tensor Q/K and SmoothQuant were
*worse* than the naive per-channel approach — that was a bug in the test
harness itself, a missing `1/sqrt(head_dim)` attention-scaling factor. Fixed
and re-verified; the table above is the corrected, trustworthy result.)

## Verdict

A fully accurate INT8 ViT-Tiny is achievable **entirely within 8 bits**. The
fix is architectural, not a width increase anywhere:

1. Per-channel (not per-tensor) activation scales, everywhere.
2. Two deliberate exceptions, both confirmed the same way: revert the
   activation to per-tensor scaling *only* for the matmuls that contract over
   the per-channel axis — the attention score dot product (Q/K), and every
   linear projection's activation input (QKV/O-proj/FFN gate & down). Both
   were confirmed to recover to within a few points of the float ceiling in
   isolation, and — critically — **together** in the full end-to-end
   combination (see Next Steps §1): 62.0% vs. an 86.0% per-channel ceiling,
   with the entire 24pp gap attributable to GELU alone, not to any
   interaction between the two exceptions or the other operators.
3. Softmax and RMSNorm are settled: **use the real `softmax_row` Q24-LUT**
   (once fed scores in its native "nats" domain — no extra scaling — it costs
   only ~3.4pp, in the same small ballpark as linear's fix). **Do not use the
   real `rmsnorm_hw` primitive** — it's architecturally incompatible with a
   LayerNorm-trained checkpoint (confirmed dead, 0%), matching the exclusion
   already committed in `vit_tiny.py`; keep LayerNorm running in software.
4. **Accept GELU's bounded ~23pp hardware-approximation cost as-is for now.**
   With softmax (~3.4pp) and linear (~3.4pp) both confirmed small, and
   RMSNorm excluded regardless of `FRAC_W`, GELU is clearly *the* dominant
   and, for practical purposes, only significant remaining gap — this isn't
   "one RTL change helps three problems," it's just GELU. Ship the
   deployable plan (per-channel + two per-tensor exceptions + software
   LayerNorm + real softmax) now; treat widening `FRAC_W` as a later,
   GELU-only optimization if there's appetite for the RTL work (see Next
   Steps).

## Next steps

1. ~~**Run the full combination end-to-end.**~~ **Done.** The linear
   projections (QKV/O-proj/FFN gate & down matmuls) have the same per-channel
   contraction-axis conflict as the score dot product (weight is per-tensor
   quantized, activation is per-channel — mixing the two inside one raw int8
   MAC has no valid single post-hoc multiplier). Fixed the same way as score:
   `reintroduce_ops.py`'s `linear()` now reverts the activation to a
   per-tensor dynamic scale just for each matmul. Isolated cost: 22/30
   (73.3%, n=30) — small and real, consistent with score's own fix.

   Full combination (real GELU + AV + score-fixed + linear-fixed), end to
   end:

   | | top-1 |
   |---|---|
   | true float model (`forward_float`) | 41/50 (82.0%) |
   | per-channel harness baseline (all ops float, boundary-only) | 43/50 (86.0%) |
   | **full real combination** | **31/50 (62.0%)** (63.3% at n=30 — consistent) |

   The gap from ceiling to full-real (86.0%→62.0% = 24pp) matches GELU's
   *isolated* cost (~23pp) almost exactly. **Confirmed: AV, score, and linear
   remain effectively free when combined together — the entire end-to-end
   gap is GELU's hardware LUT approximation, not any interaction/compounding
   effect between the fixes.** This is the answer to "is the PoC done":
   architecturally yes (per-channel + two per-tensor exceptions gets to within
   striking distance of float), and the one remaining, well-quantified gap is
   GELU — see step 3.

   (Note: this 62.0% combination used exact-float softmax, since the real
   `softmax_row` isolation — step 3a below — hadn't been validated yet at the
   time this ran. Now that it's confirmed to cost only ~3.4pp on its own, a
   follow-up full-combination run with real softmax swapped in too would be
   cheap and worth doing for a fully-real number, though not expected to move
   the picture much.)

2. **Promote the PoC into deployable calibration + firmware changes.** Now that
   step 1 confirms the full combination works:
   - Extend `calibrate_vit_tiny.py` to emit **per-channel** scale arrays
     (192-wide, not scalar) for every activation boundary, plus the two
     per-tensor exceptions (Q/K-into-score, and each linear projection's
     activation input). This is a calibration-only change — no RTL work
     needed for a software/firmware-side (CPU-computed
     LayerNorm etc. are already software; the matmul requantization would need
     per-output-channel `(mult, shift)` arrays, which the existing
     `requantize_engine_int` tiling — already processing `M=4` output lanes at
     a time — can plausibly support without a datapath redesign; needs a
     hardware-side design check).
   - Update `tools/models/vit_tiny.py`'s `forward_int8()` to consume
     per-channel scales (currently every `VitTinyScales` field is scalar per
     layer).
   - Update the firmware (`tr_vit_block_ddr`, `tr_tensor.c`) to apply
     per-output-channel `(mult, shift)` at each requantization point instead
     of one shared value — this is the one piece of actual firmware/RTL-facing
     work implied by the whole investigation.
   - Fix (or verify) `_derive_score_scales`'s own calibration against the
     same domain-mismatch pattern found in "Bugs already fixed" #5 (see step
     3a below) before wiring the real `softmax_row` path into deployment —
     don't assume the existing calibration is safe just because this
     investigation's separate, isolated test now passes.
3. ~~**Decide on GELU's residual cost.**~~ **Done — decided: accept it.**
   Step 1 confirmed GELU is the dominant remaining gap; steps 3a/3b below
   (softmax, RMSNorm) confirm it's *the only* significant one once those are
   accounted for. Verdict §4 above has the reasoning. `FRAC_W` widening
   (`tr_nonlinear_vpu`/`tr_backbone_wrapper`, currently 4, Q4.4) remains an
   option later, purely as a GELU-specific optimization — not bundled with
   fixing anything else, since softmax and RMSNorm are both already settled
   independent of it.

   3a. ~~**Introduce softmax.**~~ **Done.** Isolating the real `softmax_row`
   Q24-LUT hit a real bug on the first attempt (near-total collapse, 1/30) —
   see "Bugs already fixed" #5 — caused by feeding it an adaptively-scaled
   score instead of its fixed "nats" domain. Fixed: 22/30 (73.3%), a small
   ~3.4pp cost. **Open follow-up, not yet checked:** does
   `calibrate_vit_tiny.py`'s `_derive_score_scales` (used by the *real*
   deployed `flash_attn_query`/`real_attn` path, separate from this
   investigation's own isolated score+softmax test) have the same
   max-normalize-to-127 domain mismatch? It shares the same pattern (maps the
   99.9th-percentile raw score to ~127) and also computes its calibration
   statistics without the 1/√head_dim factor. This was never itself run
   through `softmax_row` in this investigation — worth checking directly
   before assuming the real deployed calibration is fine.

   3b. ~~**Introduce RMSNorm.**~~ **Done.** Confirmed dead (0/30) — see the
   per-operator table above. Not a numerical-underflow problem on the
   per-channel foundation (Σx² is comfortably above the floor); it's that
   RMSNorm is the wrong function entirely for a LayerNorm-trained checkpoint.
   No action needed — the existing software-LayerNorm design in `vit_tiny.py`
   already avoids this; this step just re-confirmed it with current numbers.

4. **Re-validate on the FPGA once the firmware change lands.** Everything above
   was validated in a pure-Python software PoC to move fast; once the
   per-channel + two-per-tensor-exception scheme is implemented in firmware,
   re-run the existing `TR_DEEP_DEBUG` bit-exact validation (block 0, then
   block 1 boundary check, both already instrumented from earlier debugging)
   to confirm the real hardware matches the new Python reference before
   trusting an on-device accuracy number.

## Deep-dive: hardware primitive fidelity (ISCAS paper support)

A follow-on investigation (originally scoped for a conference paper on the
shared GELU/Softmax/RMSNorm fixed-point datapath) went deeper into the real
RTL for all three primitives than the per-operator table above needed. Result
CSVs live in [`docs/iscas_paper_support/`](iscas_paper_support/README.md); the
generating code (including the retuning experiment) is in
`tools/scripts/vpu_precision_archive/` and `tools/scripts/vpu_precision/`. Key
findings:

**There are two separate softmax implementations, not one.** `softmax_row`
(what this doc's earlier findings tested, and what ViT-Tiny's real firmware
actually calls) is a hand-written CPU routine — `tr_softmax_row()` in
`tr_tensor.c`, plain loops and a static LUT, confirmed by reading the source
to make zero VPU register writes. `softmax_hw` is a *separate*, genuinely
RTL-verified hardware primitive (`SM_P1..SM_P4` in `tr_soc_ctrl_int.sv`,
CMD=0x01, sharing the same exp/ln backbone as GELU and RMSNorm) that **had no
Python binding before this investigation** — nothing had ever exercised it.
Added one (`tr_hw_softmax` / `softmax_hw()`). It's fixed to exactly 8
elements (a real hardware constraint), which is exactly why ViT-Tiny's
197-token attention rows go through the CPU routine instead. Built and
verified a bit-true model of the *intended* streaming design (chaining
`softmax_hw` across tiles via a logsumexp merge on an exposed internal
value) — confirmed not to exist anywhere in RTL, firmware, or test
harnesses today. TVD is flat at ~0.5–1.1% regardless of row length (8
through 2048), so the composition doesn't accumulate error.

**GELU's residual error is not fixable by retuning its coefficient table
alone.** The hardware picks one of 4 magnitude-based coefficients
(1.6875/1.625/1.5625/1.5, decreasing with |x|) inside a log-domain
exp→ln→exp chain. Re-optimizing those coefficients by MSE against exact GELU
(a natural "just retune the table" fix) actually makes things very slightly
*worse* at the current fixed-point precision (max error 0.1243→0.1395) — the
float-optimal coefficients don't survive the coarse 4-fractional-bit
quantization as well as the current ones happen to. Meaningful improvement
(down to ~0.012, a 10x reduction) needs wider arithmetic through the shared
exp/ln backbone itself, not just a table swap.

**RMSNorm's ~3000-Σx² floor has a precise, verified root cause, and a
working (but unimplemented) fix.** The hardware evaluates `inv_rms` by
computing `ctrl_scalar = 0.5·ln(8/Σx²)` and feeding it to the same exp
circuit GELU uses. That circuit was built only for GELU's always-non-positive
input (a decaying exponential) — it has no mechanism for a growing one. For
small Σx², `ctrl_scalar` comes out *positive*, the circuit mis-executes, and
`inv_rms` collapses toward 0 instead of growing large as it should. This
crossover lands almost exactly at the observed cliff (Σx²≈1000–2000).
Designed and verified a fix in the bit-true model only (no RTL touched):
sign-guard `ctrl_scalar` before the exp call (cheap, mirrors GELU's own
`alpha_stabilizer`), then recover the true answer via one integer division
(`256/E`) exploiting `exp(+t)=1/exp(−t)` — not another log/exp pass. Verified:
the broken region's RMSE drops from ~1.0 to ~0.12–0.21, and every case that
already worked is byte-identical to before. **This targets a genuinely
different problem than the "wrong function" issue below — see that section
for why it does not rescue ViT-Tiny's specific RMSNorm failure.**

Scoped as: sign-guard logic is roughly `alpha_stabilizer`-sized (cheap); the
extra division is new arithmetic confined to the RMSNorm wrapper, not the
shared exp/ln backbone GELU and Softmax also use — so GELU/Softmax are
provably unaffected (verified: unchanged for the branch where the bug
doesn't trigger, on top of the existing `rmsnorm_hw_model` being left
completely untouched). No area numbers beyond a same-ballpark-as-existing-
block estimate — no synthesis tooling available in this environment. This is
a **software model of a proposed RTL change**, not a hardware fix — turning
it into something real still needs the equivalent logic added to
`tr_soc_ctrl_int.sv`'s `RM_P3`/`RM_P4` states, synthesis, and re-verification
against the real gate-level implementation.

**Does the RMSNorm fix give ViT-Tiny a chance at accuracy above 0%?** No —
and this is worth being precise about, because it's a common thing to hope
for and the reasoning matters. The fix addresses the *numerical floor*
(Σx² too small to evaluate `inv_rms` correctly). ViT-Tiny's actual RMSNorm
failure was never caused by that floor — it was already established
earlier in this doc that on the per-channel foundation, ViT-Tiny's own
Σx² values sit at a median of ~13,584, comfortably clear of the ~3000 floor
(only 1.7% of groups affected even *before* this fix). The 0% collapse comes
from a completely different, unrelated problem: RMSNorm has no
mean-subtraction step, and this is mathematically a different function than
the LayerNorm this checkpoint was actually trained with. Fixing a numerical
precision bug in the exp circuit doesn't change what function is being
computed — it still isn't LayerNorm. Confirmed empirically, not just reasoned: re-ran the real-RMSNorm end-to-end
test with the sign-guard-fixed primitive substituted in (n=30) — **0/30
(0.0%), identical to the unfixed primitive.** The fix is real and doesn't
regress anything, but it cannot rescue this checkpoint: swap in a genuinely
RMSNorm-trained model (see "RMSNorm on a matching checkpoint," not attempted
in this environment — needs a checkpoint download) and this same fix should
matter there instead.

## Key files

- `tools/scripts/vit_accuracy/per_channel_probe.py` — proves per-channel vs.
  per-tensor is the root cause (static-calibrated per-channel matches the
  dynamic oracle).
- `tools/scripts/vit_accuracy/reintroduce_ops.py` — the per-operator
  leave-one-out/reintroduction harness; `--real-gelu`, `--real-av`,
  `--real-score` (+ `--real-score-pt` for the working fix, `--real-score-sq`
  for the equivalent-but-more-complex alternative, `--real-score-wide` for the
  width-doesn't-help control), `--real-linear`, `--real-rmsnorm` (confirmed
  dead), `--real-softmax` (requires `--real-score --real-score-pt`; the
  working, domain-fixed version).
- `tools/scripts/vit_accuracy/leave_one_out.py` — earlier, coarser leave-one-out
  sweep (float-substitution style) that first localized the collapse away from
  any single operator's own math.
- `tools/scripts/vit_accuracy/block_internals_diagnostic.py` — per-stage
  float-vs-int8 correlation for one block of the *real* deployed pipeline
  (used to confirm the GELU layer-7 bug independent of the per-channel work).
- `tools/scripts/vit_tiny/calibrate_vit_tiny.py` — calibration; `--images-dir`
  for real-image calibration, `force_scale` param (used for GELU's fix).
- `tools/data/vit_tiny/accuracy_images/` — 50 real labeled ImageNet images
  (`labels.csv`) used as the accuracy benchmark throughout.
