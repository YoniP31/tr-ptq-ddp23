# Llama on the VPU: related work

Scope: how this work compares with published nonlinear-operator and integer-only LLM inference work. Audience: researchers writing up or positioning the
results. Status: first pass of the papers 2026-10-19; our numbers updated to the frozen design 2026-11-21. Every entry says how much of the paper was read; numbers marked *(abstract)* or *(search summary)* were not
checked against the paper body.

## Summary

- Published nonlinear-unit papers fall in three groups: **vision/BERT-only** (SOLE, QUARK, NN-LUT), **large LLMs** (I-LLM, NLI, MIVE, the integer pipeline of
  Zhao et al.: Llama-2/3 at 7B to 70B), and **system-level** FPGA/ASIC LLM accelerators (FlightLLM, LlamaF). None reports a **1B-scale** model with the
  nonlinear operators approximated, and none uses one shared log/exp datapath for RMSNorm, SwiGLU and softmax together.
- Where perplexity is reported, the cost of approximating the nonlinear operators is small: +0.4% (Llama-3.1-8B), about +3% (Llama-2-7B, one-decimal
  rounding), +0.3% on WikiText at W6A6 (LLaMA-7B). Ours (the frozen design) is **+1.80% over the W8A8 dataflow on Llama-3.2-1B-Instruct, +1.61% on
  Llama-3.2-3B and +2.44% on Llama-3.1-8B** at 256-token windows (+2.07%, +1.60%, +2.38% at 2048 tokens), with 8-bit operator inputs and 12-bit
  operator outputs (see [Comparison](#comparison-with-our-numbers)). The first reading of the earlier design was +9.7%.
- The one published failure mode that matches ours is **large-range SiLU inputs**: NN-LUT collapses on outlier-heavy models; our gate clip at +-7.94 carries
  most of the SwiGLU output energy in some layers.

## Papers

| Paper | Venue / id | Covers | Result relevant to us | Read |
|---|---|---|---|---|
| I-BERT, Kim et al. | ICML 2021, [2101.01321](https://arxiv.org/abs/2101.01321) | integer-only GELU, softmax, LayerNorm for BERT/RoBERTa | origin of the integer polynomial approximations reused by later LLM work | abstract |
| Softermax (Purdue / NVIDIA) | 2021, [2103.09301](https://arxiv.org/abs/2103.09301) | softmax: base-2 exponent, low precision, online normalization | 2.35x energy at 0.90x area vs a baseline *(search summary)*; the online normalization is the same idea as our cross-tile log-sum-exp | search summary |
| Online normalizer for softmax (Milakov and Gimelshein) | [1805.02867](https://arxiv.org/abs/1805.02867) | one-pass running max and sum | basis of FlashAttention and of our tile combine | search summary |
| FlashAttention, Dao et al. | [2205.14135](https://arxiv.org/abs/2205.14135) | tiled exact attention | our flash-style attention over 8-key tiles | abstract |
| NN-LUT | DAC 2022, [2112.02191](https://arxiv.org/abs/2112.02191) | LUT from a small network for all BERT nonlinearities | baseline of NLI; collapses on outlier-heavy LLMs (below) | abstract |
| SmoothQuant | [2211.10438](https://arxiv.org/abs/2211.10438) | W8A8 PTQ | our checkpoint is SmoothQuant + GPTQ (RedHatAI W8A8) | search summary |
| StreamingLLM | ICLR 2024, [2309.17453](https://arxiv.org/abs/2309.17453) | attention sinks | explains why a bad BOS (we saw it with the VPU RMSNorm) breaks every later token | search summary |
| Massive Activations, Sun et al. | [2402.17762](https://arxiv.org/abs/2402.17762) | few huge, nearly constant activations that act as biases | the BOS residual our RMSNorm cannot handle | abstract |
| Smooth-SwiGLU / FP8 training, Fishman et al. | ICLR 2025, [2409.12517](https://arxiv.org/abs/2409.12517) | SwiGLU amplifies outliers over long training; per-channel scaling fix | SwiGLU outliers are a known, general problem | search summary |
| I-LLM, Hu et al. | [2405.17849](https://arxiv.org/abs/2405.17849) | integer-only LLM PTQ: DI-Exp (shifts), DI-ClippedSoftmax (c = 15), DI-Norm (bit-wise isqrt), DI-SwiGLU (x * sigmoid from DI-Exp); 8-bit activations in nonlinear operators | WikiText-2, W6A6, LLaMA-7B: 5.83 (FSBR) -> 5.83 / 5.83 / 5.85 after adding DI-Softmax / DI-SwiGLU / DI-Norm; C4 7.02 -> 7.35 with DI-Norm; no hardware numbers | tables read |
| SOLE, Wang et al. | [2510.17189](https://arxiv.org/abs/2510.17189) | softmax (log2-quantized exp, log-based division) and LayerNorm (4-bit statistics) | DeiT/Swin/BERT only, no decoder LLM; 28 nm, 3.04x / 3.86x energy vs Softermax / NN-LUT (softmax / LayerNorm units) | body read |
| QUARK, 2025 | [2511.06767](https://arxiv.org/abs/2511.06767) | one shared block for softmax, GELU, LayerNorm (shift-add exp/log) | ViT/Swin/BERT only; ZCU102 at 300 MHz; closest in spirit to a shared datapath, but GELU and no LLM | body read |
| NLI, Yu et al. | ICLR 2026, [2602.02988](https://arxiv.org/abs/2602.02988) | SiLU, RMSNorm (rsqrt), softmax (exp) by non-uniform linear interpolation, 259 cutpoints, FP16 | WikiText-2: Llama3-8B 6.14 = FP32 6.14 (NN-LUT 8.28); Llama3-70B 2.86 (NN-LUT 5.13); Qwen2.5-7B NN-LUT diverges (28194); 28 nm, 7,787 um^2, 34 mW | body read |
| Zhao et al., "LLM Inference in a Flash!" | [2609.16161](https://arxiv.org/abs/2609.16161) | integer-only W8A8 LLM for compute-in-flash: I-BERT polynomial exp for softmax and SiLU, Newton-Raphson isqrt, token-wise INT16 for softmax/RMSNorm inputs | Llama-3.1-8B WikiText-2: FP16 7.5454, W8A8 + SmoothQuant 7.5511, + integer nonlinear 7.5803 (INT16 requantization needed: the naive version gives NaN) | body read |
| MIVE, Alexandridis and Dimitrakopoulos | [2606.17781](https://arxiv.org/abs/2606.17781) | softmax, LayerNorm, RMSNorm on one integer PWL engine | Llama2-7B WikiText 5.8 -> 6.0 (INT8 + MIVE); OPT-30B LAMBADA 81% -> 80%; 28 nm, 2 GHz, 4,811 um^2, 9.5 mW (hardware length 8) | body read |
| Mugi, Price et al. | ASPLOS 2026, [2601.10823](https://arxiv.org/abs/2601.10823) | value-level parallelism for nonlinear operators and small-batch GEMM | better end-to-end accuracy than existing nonlinear approximations *(abstract)* | abstract |
| FlightLLM | FPGA 2024, [2401.03868](https://arxiv.org/abs/2401.03868) | LLM accelerator on Alveo U280, sparsity + quantization | 6.0x energy efficiency vs V100S on LLaMA2-7B *(abstract)* | abstract |
| LlamaF | [2409.11424](https://arxiv.org/abs/2409.11424) | TinyLlama-1.1B on ZCU102 | 14.3 to 15.8x over the on-board ARM, 6.1x power efficiency *(abstract)* | abstract |

Also seen, not read beyond a summary: SoftmAP ([2411.17847](https://arxiv.org/abs/2411.17847), integer softmax on associative processors, Llama-2 perplexity),
GQA-LUT ([2403.19591](https://arxiv.org/abs/2403.19591), INT8 LUT approximation, 81% area saving *(abstract)*), "Reusing Softmax hardware for GELU"
([2402.10118](https://arxiv.org/abs/2402.10118)), ConSmax ([2402.10930](https://arxiv.org/abs/2402.10930), its published area and power numbers changed between versions),
SwiftTron ([2304.03986](https://arxiv.org/abs/2304.03986)), and an MDPI Micromachines paper on Softmax/RMSNorm approximations for LLaMA2-7B on an Alveo U55C
([doi 10.3390/mi17010084](https://doi.org/10.3390/mi17010084); the site refused automated access).

## Comparison with our numbers

| Work | Model | Protocol | Nonlinear-operator cost (perplexity) |
|---|---|---|---|
| Zhao et al. | Llama-3.1-8B | WikiText-2, W8A8 | 7.5511 -> 7.5803 (+0.4%) |
| MIVE | Llama2-7B | WikiText, INT8 | 5.8 -> 6.0 (about +3%, one decimal) |
| I-LLM | LLaMA-7B | WikiText-2, W6A6 | 5.83 -> 5.85 (+0.3%) |
| NLI | Llama3-8B | WikiText-2 | 6.14 -> 6.14 (0%); NN-LUT +35% |
| **this work** (frozen design) | **Llama-3.2-1B-Instruct** | WikiText-2, 300 x 256-token windows, against the W8A8 dataflow | **22.846 -> 23.256 (+1.80%)**; 4 x 2048 tokens: 15.108 -> 15.422 (+2.07%) |
| **this work** (frozen design) | **Llama-3.2-3B-Instruct** | same, W8A8 (RedHat AI) | **16.832 -> 17.102 (+1.61%)**; 2048 tokens +1.60% |
| **this work** (frozen design) | **Llama-3.1-8B-Instruct** | same, W8A8 (RedHat AI) | **11.332 -> 11.609 (+2.44%)**; 2048 tokens +2.38% |

Reading it honestly:

- The cost here is of the same order as the published figures (+0.3% to +3%), at the upper end, and the settings are not equal: a **1B model** (published evidence says small models are
  more sensitive to quantization *(search summary of CALM, 2512.16282, not checked)*), **256-token windows** with the first token not scored, and an
  **Instruct** model. Absolute perplexities are not comparable across papers; only the relative cost is, and only roughly.
- Our datapath is narrower than most: activations into the nonlinear units are 8 bits (Q4.4 gate, Q4.4 scores, int8 RMSNorm input), outputs 12 bits (RMSNorm Q6.6, SwiGLU). Zhao et al. report that
  naive integer approximations diverge until the softmax and RMSNorm inputs are held at INT16; I-LLM and MIVE keep 8-bit activations but add
  dynamic scales or per-token handling.
- The published failure that resembles ours is **SiLU input range**: NLI shows NN-LUT blowing up on outlier-heavy models (Qwen2.5-7B: perplexity 28194) and
  SiLU inputs beyond +-100 in the Qwen models (their Fig. 1a); our gate is clipped at +-7.94 and 0.002% of the elements carry 87% of the SwiGLU output energy in
  layers 0, 1, 13, 14 and 15. NLI's remedy (non-uniform cutpoints over a wide FP16 range) points to a wider or non-uniform gate path; for large positive inputs `silu(x)` is `x`.
- Distinct from all of the above: one shared log/exp datapath serving RMSNorm, SwiGLU and softmax, measured at 1B scale, with the hardware model bit-exact to the
  firmware and a perplexity reading of the shipped design.

## Suggested experiments to make the comparison fair

1. Calibration done: at **2048-token windows** (4 windows, 8,184 scored tokens) Llama-3.2-1B-Instruct gives fp16 14.92 and W8A8 15.14 (+1.5%), against 25.07 and 25.65 at 256 tokens.
   Published base-model figures are lower still (CALM: 11.41), so absolute values never match across papers. Report the cost always as the change from the W8A8 baseline.
   The hardware path at 2048 tokens: +2.07% over W8A8 (1B), +1.60% (3B), +2.38% (8B) ([accuracy study](accuracy-study.md)).
2. In the GPU port, implement the **published approximations as baselines on the same model and protocol**: I-BERT / I-LLM polynomial and shift exp,
   Newton-Raphson or bit-wise isqrt, an NN-LUT with 259 entries, and an NLI-style non-uniform interpolation, each in the VPU's operand widths and in FP16/INT16.
3. Operator ablation (which of RMSNorm, SwiGLU, softmax costs what): done ([accuracy study](accuracy-study.md)); the gate path (wider gate range, or `silu(x) = x` beyond a threshold) was not pursued.
4. A hardware-cost normalization: published areas are at 28 nm in um^2; ours is Genus cell area at 65 nm in library units (VPU 46,679 in the SoC). Compare equivalent
   function and throughput after scaling, or synthesize the VPU at 28 nm if a library is available.

## Read in full (PDFs supplied 2026-10-19)

| Paper | What it adds |
|---|---|
| NLI (ICLR 2026) | Fig. 1a: SiLU inputs exceed +-100 in Qwen2.5-32B and Qwen3-8B; the Llama3 models have a smaller range. A +-150 domain covers >=99.9% of activations in their measurement. NLI engine: 4-stage FP16 pipeline, 1 element/cycle at 1 GHz, SMIC 28 nm, 7,787 um^2, 34 mW. Their NN-LUT baseline is a re-implementation (code not public). |
| LUT-APP (DATE 2026) | PWL unit for exp, reciprocal, rsqrt, GELU, SiLU with FP in/out. Wikitext-2: Llama2-7B 5.477 -> 5.481 (8 entries) / 5.477 (16); Falcon-7B 6.631 -> 6.695 / 6.630; Mistral-7B 5.154 -> 5.162 / 5.160. Samsung 28 nm, 500 MHz: 818 um^2, 0.27 mW (8 entries); 1,332 um^2, 0.58 mW (16). Area is the function unit only; the sum, max and divide logic around it is not included. |
| Micromachines 2026, 17, 84 | Llama2-7B, W8A8 with group size 32 on the operator inputs, Wikitext-2 via llama.cpp: FP16 5.4736, W8A8 5.4940, + Softmax and RMSNorm approximations 5.4973 (+0.06% over W8A8; Softmax +0.0021, RMSNorm +0.0015). Softmax is a 512-entry bipartite exp table plus a **log-domain division** (leading-one detector + small ln table, the exp unit reused for the output stage); RMSNorm is LOD + 32-entry and 256-entry tables. This is the closest published prior art to our shared log/exp idea; it shares the exp unit within softmax only, not across operators. Alveo U55C, 300 MHz: Softmax 3,112 LUT, 0 DSP, 10.5 BRAM; RMSNorm 3,954 LUT, 18 DSP, 16 BRAM; 224 / 285 M elements/s (32x2048 / 128x4096). |
| CALM | Llama-3.2-1B Wikitext-2: FP16 11.41, W4A8 (g128) 11.70 to 12.23 depending on method (+2.5% to +7%). Confirms 1B models are the most quantization-sensitive in the family. Not about nonlinear operators. |

## Papers still missing

1. I-LLM W8A8 numbers (figure only) and the Smooth-SwiGLU details of 2409.12517.
2. MIVE's comparison references (Spagnolo et al., Kim et al., Shao et al.).
3. Zhao et al. 2609.16161, Appendix B (latency and energy of integer against offloaded nonlinear operators).
4. Any paper with the TR-PTQ / Taylor-region method itself: cite your own prior work.
