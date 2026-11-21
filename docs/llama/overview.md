# Llama-3.2-1B on the shared VPU: overview

Scope: the nonlinear operators of a W8A8 Llama-3.2-1B on the TR-PTQ vector processing unit (VPU).
Audience: anyone new to this work. Status: software study complete; RTL implemented and verified bit-exact against
C++ golden models; synthesis meets 3.3 ns. See the [roadmap](ROADMAP.md) for what is open.

## Goal

Run the three nonlinear operators of Llama (RMSNorm, SwiGLU, attention softmax) on the one shared datapath of the
TR-PTQ VPU, with as little added hardware as possible, and find out which changes to that datapath are mandatory,
which trade area against accuracy, and which are not worth building.

## Approach

1. Take a production W8A8 checkpoint (`RedHatAI` Llama-3.2-1B, int8 linear layers untouched, attention and norms in
   float as in its recipe) as the backbone.
2. Replace one nonlinear operator at a time with a bit-level model of the VPU datapath and measure the damage on
   real captured activations and end to end (logit correlation against fp16). Attribute the error stage by stage.
3. Fix the dominant causes in the shared blocks, keep the fixes that matter, drop the rest ([accuracy study](accuracy-study.md)).
4. Implement the result in RTL, one block at a time, each against a C++ golden model that equals the Python reference
   ([hardware specification](hardware-spec.md)).
5. Synthesize and close timing ([synthesis results](synthesis-results.md)).

## Result

Perplexity of the frozen design (RTL `353d5e4`) on WikiText-2 against each model's own all-exact W8A8 dataflow ([accuracy study](accuracy-study.md#validation-on-llama-32-3b-and-llama-31-8b)), no per-model tuning beyond the attention scales:

| Model | 300 windows of 256 tokens | 4 windows of 2048 tokens |
|---|---|---|
| Llama-3.2-1B | +1.80% | +2.07% |
| Llama-3.2-3B | +1.61% | +1.60% |
| Llama-3.1-8B | +2.44% | +2.38% |

The first study, before the perplexity work, used the 16-layer logit correlation against fp16, mean of 4 short prompts:

| Configuration | Correlation | Correct next token |
|---|---|---|
| exact operators (the production model) | 0.9938 | 4/4 |
| all three operators on the shared datapath, `RECOMMENDED` | 0.9687 | 4/4 |
| all three, `FALLBACK` (cheaper, software only) | 0.9513 | 4/4 |
| all three as shipped before this work | about 0.21 (France prompt) | no |

Nearly all of the original error came from a few causes in shared blocks (the logarithm unit and the
output/requantization stage), not from per-operator logic. One logarithm unit serves all three operators.

Hardware: `tr_soc_top_int` at 3.3 ns, 180,303 cell area, of which the VPU is 46,679 ([synthesis results](synthesis-results.md)).

## Where things live

| What | Where |
|---|---|
| Python reference of the datapath (the specification) | `tools/models/vpu_ops.py`, `vpu_softmax_attn.py` |
| Model of the full network, study scripts | `tools/models/llama32_1b.py`, `tools/scripts/llama32_1b/` |
| Golden vectors for ports | `tools/data/llama32_1b/golden/` |
| RTL (submodule) | `src/ips/tr_ptq/`, branch `tr-vpu_rtl` |
| RTL golden models, regressions | `src/ips/tr_ptq/emulation/`, `verification/` |
| Platform wrapper (command dispatch) | `src/ips/xbox/xbox_xlr_trsoc.sv` |
| Synthesis flow and reports | repository TR-PTQ, branch `tr-vpu_synthesis` |

## Branches and tags

| Ref | Meaning |
|---|---|
| `llama-research` (this repository) | this work |
| `ISCAS-20261013` (this repository) | frozen ViT-Tiny snapshot; its RTL submodule is pinned to the tag below. ViT, GELU and the paper baselines live only there |
| tag `tr-vpu_rtl-ISCAS-20261013` (TR-PTQ) | paper-era RTL (single-tile RMSNorm, GELU always built) |
| tag `tr-vpu_synthesis-ISCAS-20261013` (TR-PTQ) | paper-era synthesis reports |

`llama-research` carries no ViT code, data, documents or GELU hardware: the two works use different RTL, and the ISCAS
branch is the place to reproduce the paper.
