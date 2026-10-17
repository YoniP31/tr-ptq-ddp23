# ViT-Tiny INT8 accuracy: findings

Scope: why the INT8 ViT-Tiny pipeline scored 0% top-1 and what fixes it. Audience: anyone working on the ViT flow.
Status: frozen at the paper snapshot (branch `ISCAS-20261013`). The fixes below are the validated plan; the firmware
change that deploys them is not part of the Llama work.

## Result

A fully accurate INT8 ViT-Tiny needs no width increase. The deployed pipeline scored 0% top-1 on real labeled images
against 82% for the float model, because activations were quantized with one scale per tensor. Per-channel
scales fix it. All numbers are from a software proof of concept on 30 to 50 labeled ImageNet images
(`tools/data/vit_tiny/accuracy_images/`).

| Scheme (all internal ops in float, checkpoints round-tripped through int8) | Top-1 (n = 50) |
|---|---|
| no quantization | 41/50 (82.0%) |
| per-tensor dynamic int8 | 0/50 (0.0%) |
| per-channel dynamic int8 (oracle) | 42/50 (84.0%) |
| per-channel static int8 (calibrated, deployable) | 42/50 (84.0%) |

## Root cause

A handful of outlier channels force a per-tensor scale that crushes every other channel's resolution. Static per-channel
calibration, computed once from real images, matches the dynamic oracle exactly.

## Hardware operators on the per-channel foundation

Each hardware-matching operator reintroduced one at a time (`tools/scripts/vit_accuracy/reintroduce_ops.py`, n = 30):

| Operator | Result | Verdict |
|---|---|---|
| GELU (`gelu_hw`, domain fixed) | 76.7% to 53.3% (about 23 points) | real and bounded: the hardware table's own error; accepted |
| attention value sum (`attn @ V`) | no cost | contracts over the sequence axis, not the channel axis |
| score dot product, per-channel Q/K | 63.3% | structural scale conflict on `head_dim`; widening to 16 bits does not help |
| score, per-tensor Q/K for this step only | 80.0% | fixed |
| linear projections, per-tensor activation input | 73.3% (about 3.4 points) | same fix as the score |
| softmax (`softmax_row`, scores fed directly in nats) | 73.3% (about 3.4 points) | fixed; the first attempt (adaptive scale) zeroed about 99% of the keys |
| RMSNorm primitive instead of LayerNorm | 0% | architecture mismatch (no mean subtraction); keep LayerNorm in software |

Deployable plan: per-channel activation scales everywhere, per-tensor only for the matmuls that contract over the
per-channel axis (score and every linear input), real softmax, software LayerNorm, GELU error accepted. Full
combination: 62.0% against an 86.0% per-channel ceiling, with the whole gap attributable to GELU.

## Bugs found on the way (fixed)

1. `saturating_add` wrapped on int8 overflow instead of saturating like the hardware `tr_add()`.
2. `pos_embed` and `cls_token` were quantized at their own scale instead of the patch scale.
3. Calibration used synthetic noise instead of real images (`calibrate_vit_tiny.py --images-dir`).
4. GELU domain: the hardware assumes Q4.4 input (scale 1/16); the pre-GELU requantizer scale was percentile-fit per layer
   (layer 7: 0.1846 against about 0.05). Now `HW_GELU_SCALE = 1/16`.
5. Softmax domain: the exp table works in nats directly; a data-adaptive scale destroyed it. Feed the correctly scaled
   scores straight in.

## Files

| File | Purpose |
|---|---|
| `tools/scripts/vit_accuracy/per_channel_probe.py` | proves per-channel against per-tensor |
| `tools/scripts/vit_accuracy/reintroduce_ops.py` | per-operator reintroduction harness |
| `tools/scripts/vit_accuracy/block_internals_diagnostic.py` | per-stage correlation for one block of the deployed pipeline |
| `tools/scripts/vit_tiny/calibrate_vit_tiny.py` | calibration (`--images-dir`, `force_scale`) |
