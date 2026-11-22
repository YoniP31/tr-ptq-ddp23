# Llama on the VPU: related work

Scope: how this work compares with published nonlinear-operator hardware and integer-only LLM inference. Audience: researchers positioning the results.
Status: the papers below were read (body or tables); our numbers are those of the frozen design (RTL `353d5e4`). Papers known only from an abstract are listed at the end without claims.

## Summary

- Published nonlinear-unit papers fall in three groups: vision/BERT-only (SOLE, QUARK), large LLMs (I-LLM, NLI, MIVE, LUT-APP, the integer pipeline of Zhao et al.: 7B to 70B), and system-level accelerators. None reports a model below 7B with the nonlinear operators approximated, and none uses one shared log/exp datapath for RMSNorm, SwiGLU and softmax together.
- Where perplexity is reported, the cost of approximating the nonlinear operators is small: +0.4% (Llama-3.1-8B), about +3% (Llama-2-7B, one-decimal rounding), +0.3% (LLaMA-7B at W6A6), +0.06% (Llama2-7B, Kang and Wang). Ours is +1.80% over the W8A8 dataflow on Llama-3.2-1B, +1.61% on Llama-3.2-3B and +2.44% on Llama-3.1-8B at 256-token windows (+2.07%, +1.60%, +2.38% at 2048 tokens), with 8-bit operator inputs and 12-bit operator outputs.
- The one published failure mode that matches ours is large-range SiLU inputs: NN-LUT collapses on outlier-heavy models (NLI), and our gate clip at +-7.94 carries most of the SwiGLU output energy in some layers.

## Papers read

| Paper | Venue / id | Covers | Result relevant to us | Read |
|---|---|---|---|---|
| I-LLM, Hu et al. | [2405.17849](https://arxiv.org/abs/2405.17849) | integer-only LLM PTQ: DI-Exp (shifts), DI-ClippedSoftmax (c = 15), DI-Norm (bit-wise isqrt), DI-SwiGLU; 8-bit activations in nonlinear operators | WikiText-2, W6A6, LLaMA-7B: 5.83 (FSBR) -> 5.83 / 5.83 / 5.85 after adding DI-Softmax / DI-SwiGLU / DI-Norm; no hardware numbers | tables |
| SOLE, Wang et al. | [2510.17189](https://arxiv.org/abs/2510.17189) | softmax (log2-quantized exp, log-based division) and LayerNorm (4-bit statistics) | DeiT/Swin/BERT only, no decoder LLM; 28 nm, 3.04x / 3.86x energy vs Softermax / NN-LUT | body |
| QUARK, 2025 | [2511.06767](https://arxiv.org/abs/2511.06767) | one shared block for softmax, GELU, LayerNorm (shift-add exp/log) | ViT/Swin/BERT only; ZCU102 at 300 MHz; a shared datapath, but GELU and no LLM | body |
| NLI, Yu et al. | ICLR 2026, [2602.02988](https://arxiv.org/abs/2602.02988) | SiLU, RMSNorm (rsqrt), softmax (exp) by non-uniform linear interpolation, 259 cutpoints, FP16 | WikiText-2: Llama3-8B 6.14 = FP32 6.14 (NN-LUT 8.28); Llama3-70B 2.86 (NN-LUT 5.13); Qwen2.5-7B NN-LUT diverges (28194); SiLU inputs beyond +-100 in Qwen2.5-32B and Qwen3-8B (Fig. 1a), a smaller range in Llama3; 28 nm, 7,787 um^2, 34 mW, 4-stage pipeline, 1 element per cycle at 1 GHz | body |
| Zhao et al., "LLM Inference in a Flash!" | [2609.16161](https://arxiv.org/abs/2609.16161) | integer-only W8A8 LLM for compute-in-flash: I-BERT polynomial exp for softmax and SiLU, Newton-Raphson isqrt, token-wise INT16 for softmax/RMSNorm inputs | Llama-3.1-8B WikiText-2: FP16 7.5454, W8A8 + SmoothQuant 7.5511, + integer nonlinear 7.5803 (INT16 requantization needed: the naive version gives NaN) | body |
| MIVE, Alexandridis and Dimitrakopoulos | [2606.17781](https://arxiv.org/abs/2606.17781) | softmax, LayerNorm, RMSNorm on one integer PWL engine | Llama2-7B WikiText 5.8 -> 6.0 (INT8 + MIVE); OPT-30B LAMBADA 81% -> 80%; 28 nm, 2 GHz, 4,811 um^2, 9.5 mW (hardware length 8) | body |
| LUT-APP, Yoon et al. | DATE 2026 | piecewise-linear unit for exp, reciprocal, rsqrt, GELU, SiLU with FP input and output around an INT8 multiply-add datapath | WikiText-2: Llama2-7B 5.477 -> 5.481 (8 entries) / 5.477 (16); Falcon-7B 6.631 -> 6.695 / 6.630; Mistral-7B 5.154 -> 5.162 / 5.160; Samsung 28 nm, 500 MHz, 0.9 V: 818 um^2, 0.27 mW (8 entries), 1,332 um^2, 0.58 mW (16); one function unit, the extra transformations some functions need are not included | body |
| Kang and Wang, Micromachines 2026, 17, 84 | [doi 10.3390/mi17010084](https://doi.org/10.3390/mi17010084) | softmax and RMSNorm approximations for LLaMA2-7B | W8A8 with group size 32, WikiText-2 via llama.cpp: FP16 5.4736, W8A8 5.4940, + softmax and RMSNorm approximations 5.4973 (+0.06% over W8A8). Softmax: 512-entry bipartite exp table plus a log-domain division (leading-one detector and a small ln table, the exp unit reused for the output stage); RMSNorm: LOD + 32- and 256-entry tables. The closest prior art to the shared log/exp idea, within softmax only. Alveo U55C, 300 MHz: softmax 3,112 LUT, 0 DSP, 10.5 BRAM; RMSNorm 3,954 LUT, 18 DSP, 16 BRAM | body |
| CALM | [2512.16282](https://arxiv.org/abs/2512.16282) | quantization of small models | Llama-3.2-1B WikiText-2: FP16 11.41, W4A8 (g128) 11.70 to 12.23 depending on method (+2.5% to +7%); 1B models are the most quantization-sensitive of the family. Not about nonlinear operators | body |

## Comparison with our numbers

| Work | Model | Protocol | Nonlinear-operator cost (perplexity) |
|---|---|---|---|
| Zhao et al. | Llama-3.1-8B | WikiText-2, W8A8 | 7.5511 -> 7.5803 (+0.4%) |
| MIVE | Llama2-7B | WikiText, INT8 | 5.8 -> 6.0 (about +3%, one decimal) |
| I-LLM | LLaMA-7B | WikiText-2, W6A6 | 5.83 -> 5.85 (+0.3%) |
| NLI | Llama3-8B | WikiText-2 | 6.14 -> 6.14 (0%); NN-LUT +35% |
| LUT-APP | Llama2-7B | WikiText-2 | 5.477 -> 5.481 (+0.07%, 8 entries) |
| Kang and Wang | Llama2-7B | WikiText-2, W8A8 | 5.4940 -> 5.4973 (+0.06%) |
| **this work** | **Llama-3.2-1B-Instruct** | WikiText-2, 300 x 256-token windows, against the W8A8 dataflow | **22.846 -> 23.256 (+1.80%)**; 4 x 2048 tokens: 15.108 -> 15.422 (+2.07%) |
| **this work** | **Llama-3.2-3B-Instruct** | same, W8A8 (RedHat AI) | **16.832 -> 17.102 (+1.61%)**; 2048 tokens +1.60% |
| **this work** | **Llama-3.1-8B-Instruct** | same, W8A8 (RedHat AI) | **11.332 -> 11.609 (+2.44%)**; 2048 tokens +2.38% |

Reading it:

- The cost here is of the same order as the published figures (+0.06% to +3%), at the upper end, and the settings are not equal: a smaller model for the 1B (1B models are the most quantization-sensitive of the family, CALM), 256-token windows with the first token not scored, Instruct models, and a datapath fixed at 8-bit inputs and 12-bit outputs. Absolute perplexities are not comparable across papers; only the relative cost is, and only roughly. The published approximations were not re-run in this protocol.
- Our datapath is narrower than most: activations into the nonlinear units are 8 bits (Q4.4 gate, Q4.4 scores, int8 RMSNorm input), outputs 12 bits (RMSNorm Q6.6, SwiGLU). Zhao et al. report that naive integer approximations diverge until the softmax and RMSNorm inputs are held at INT16; I-LLM and MIVE keep 8-bit activations but add dynamic scales or per-token handling; LUT-APP and NLI take floating-point inputs.
- The published failure that resembles ours is the SiLU input range: NLI shows NN-LUT blowing up on outlier-heavy models and SiLU inputs beyond +-100 in the Qwen models; our gate is clipped at +-7.94 and 0.002% of the elements carry 87% of the SwiGLU output energy in layers 0, 1, 13, 14 and 15 of the 1B model. NLI's remedy (non-uniform cutpoints over a wide FP16 range) points to a wider or non-uniform gate path; for large positive inputs `silu(x)` is `x`.
- Context length: Llama-3.2-1B-Instruct gives fp16 14.92 and W8A8 15.14 (+1.5%) at 2048 tokens (4 windows, 8,184 scored tokens), against 25.07 and 25.65 at 256 tokens (36 windows); published base-model figures are lower still (CALM: 11.41). The cost is therefore reported as the change from the W8A8 baseline.
- Hardware: published areas are at 28 nm in um^2, ours is Genus cell area at 65 nm in um^2 (VPU 46,679 um^2 in the SoC); no normalization was made. The published units cover one function or one engine, ours the three operators with their lanes, crossbar and vector multiplier.
- Distinct from all of the above: one shared log/exp datapath serving RMSNorm, SwiGLU and softmax, measured on 1B, 3B and 8B models, with the hardware model bit-exact to the firmware.

## Cited from abstracts only

I-BERT ([2101.01321](https://arxiv.org/abs/2101.01321)), FlashAttention ([2205.14135](https://arxiv.org/abs/2205.14135)), NN-LUT ([2112.02191](https://arxiv.org/abs/2112.02191)), Massive Activations ([2402.17762](https://arxiv.org/abs/2402.17762)), Mugi ([2601.10823](https://arxiv.org/abs/2601.10823)); background not read beyond a summary: Softermax ([2103.09301](https://arxiv.org/abs/2103.09301)), the online normalizer for softmax ([1805.02867](https://arxiv.org/abs/1805.02867)), SmoothQuant ([2211.10438](https://arxiv.org/abs/2211.10438)), StreamingLLM ([2309.17453](https://arxiv.org/abs/2309.17453)), Smooth-SwiGLU ([2409.12517](https://arxiv.org/abs/2409.12517)), FlightLLM ([2401.03868](https://arxiv.org/abs/2401.03868)), LlamaF ([2409.11424](https://arxiv.org/abs/2409.11424)), GQA-LUT ([2403.19591](https://arxiv.org/abs/2403.19591)), SoftmAP ([2411.17847](https://arxiv.org/abs/2411.17847)), "Reusing Softmax hardware for GELU" ([2402.10118](https://arxiv.org/abs/2402.10118)), ConSmax ([2402.10930](https://arxiv.org/abs/2402.10930)), SwiftTron ([2304.03986](https://arxiv.org/abs/2304.03986)).
