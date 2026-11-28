# Llama on the VPU: cost of the firmware workarounds

Scope: two workarounds of the firmware dataflow of the frozen design (RTL `353d5e4`, `vpu_ops.HW`, `tables_hw.npz`) and the revision of the 1B checkpoint. Audience: thesis results chapter.
Status: measured 2026-11-28, model only (`tools/models/fw_torch.py` and the frozen tables unchanged); nothing here changes the frozen design.

## Checkpoint revision (Llama-3.2-1B W8A8)

`tools/models/llama32_1b.py` loads `CKPT_W8A8 = tools/data/llama32_1b/hf_checkpoints/int8_w8a8`, downloaded with `local_dir` (no snapshot folder). Every file's download record
(`.cache/huggingface/download/*.metadata`) and the HF cache reference `models--RedHatAI--Llama-3.2-1B-Instruct-quantized.w8a8/refs/main` give the commit

**`RedHatAI/Llama-3.2-1B-Instruct-quantized.w8a8` at `9c406c48910469db92b4d14df533b242717c7061`**

and the SHA-256 of `model.safetensors` (`cb63ec84f5b37b22601df876df8a0871c85214189988e9f568ffa4e4cd57c147`) equals the LFS hash recorded for that commit, so the weights used throughout are
that revision. (A hash `9c406c48ed3c9cf4aa8b3bb2dd8e8d7a1e3a0e0e` shares only the first 8 characters and is not this revision.) `accuracy-study.md` states that the 1B revision was not
recorded; this is it.

## Protocol

Llama-3.2-1B, windows 0..299 of 256 tokens of the WikiText-2 test split (76,200 scored tokens), the same protocol as the main table: change in perplexity against R0 (the all-exact
dataflow, 22.846) and, for each variant, the paired difference against the frozen whole path of the same run (per-window mean nll, standard error over the 300 windows;
significant when larger than twice the error). All rows are the whole path (RMSNorm, SwiGLU and integer attention on the hardware model). The frozen row reproduces the saved
frozen run exactly (max nll difference 0).

| Row | Perplexity | vs R0 (%) | vs frozen (%) |
|---|---|---|---|
| R0, all exact | 22.846 | +0.00 +- 0.00 |  |
| frozen design (BOS K/V from the exact float path, gate clipped to Q4.4) | 23.256 | +1.80 +- 0.13 | 0 |
| a. BOS K/V through the hardware RMSNorm | 23.410 | +2.47 +- 0.19 | +0.66 +- 0.18 (yes) |
| a'. BOS K/V through the hardware RMSNorm and SwiGLU | 23.488 | +2.81 +- 0.19 | +1.00 +- 0.19 (yes) |
| b. gate not clipped (12-bit gate code) | 23.268 | +1.85 +- 0.13 | +0.05 +- 0.06 (no) |

## a. First token (BOS)

The firmware takes the int8 K/V of the BOS token (position 0) from the model image; they are computed once through the exact float path, i.e. with the exact RMSNorm
(`EXACT_TOKEN_IDS` in `tools/models/llama32_1b.py`; `Model.bos_kv` in `fw_torch`). The variant runs the same context-free BOS pass with the frozen hardware RMSNorm at ln1 and ln2 of
every layer (attention of the single key = V, SwiGLU exact as in the reference pass) and quantizes the result with the image's k / v scales exactly like the image entries. Check: the
exact pass recomputed here reproduces all 8,192 K and 8,192 V codes of the image. Through the hardware RMSNorm
2,842 K codes and 3,531 V codes change (by at most 5 and
4 code steps; none saturates).

**Cost of dropping the workaround: +0.66 +- 0.18%** of perplexity against the frozen design (significant), i.e. the whole
path would read +2.47% instead of +1.80% against R0. With the BOS's SwiGLU also on the hardware model (a'):
+1.00 +- 0.19%. Every position attends to the BOS (the attention sink), so a small error in its
K/V reaches every token; the workaround costs nothing at run time (the entries are precomputed in the image).

## b. Gate clip

The SwiGLU gate enters the VPU as an int8 Q4.4 code (`SWIGLU_Q44_SCALE` = 1/16), so a gate-projection output above 127/16 = 7.94 or below -8 saturates. Counted on all gate
elements of the frozen whole-path run (300 windows, positions 1..255, 8,192 elements per position and layer; the BOS position is not in the count):

**144,119 of 10,027,008,000 elements = 0.0014%** (19,248 above 7.94, 124,871 below -8; below -8 silu is
within 0.003 of 0, so only the positive side changes the output materially). Per layer:

| Layer | above 7.94 | below -8 | fraction (%) |
|---|---|---|---|
| 0 | 0 | 0 | 0.00e+00 |
| 1 | 15 | 15,840 | 2.53e-03 |
| 2 | 0 | 0 | 0.00e+00 |
| 3 | 0 | 0 | 0.00e+00 |
| 4 | 0 | 0 | 0.00e+00 |
| 5 | 2 | 0 | 3.19e-07 |
| 6 | 2 | 6 | 1.28e-06 |
| 7 | 2 | 0 | 3.19e-07 |
| 8 | 1 | 1 | 3.19e-07 |
| 9 | 22 | 5 | 4.31e-06 |
| 10 | 16 | 0 | 2.55e-06 |
| 11 | 78 | 1 | 1.26e-05 |
| 12 | 374 | 118 | 7.85e-05 |
| 13 | 241 | 49 | 4.63e-05 |
| 14 | 375 | 1,233 | 2.57e-04 |
| 15 | 18,120 | 107,618 | 2.01e-02 |

Layer 15 (the last) holds 87% of the clipped elements, layer 1 most of the rest.

**Removing the clip: +0.05 +- 0.06%** against the frozen design (not significant). The variant keeps the Q4.4 resolution
with a 12-bit gate code (range +-128), the sigma table saturated outside its 256 codes and the silu scratch widened by the same 4 bits, everything else frozen. The clip costs nothing
measurable on these windows; the earlier observation that the few clipped elements carry much of the SwiGLU output energy in some layers (operator-level study, short prompts) does not
show up in the perplexity.

## Reproducing

```
python3 tools/scripts/llama32_1b/fw_workarounds.py tools/data/llama32_1b/fw tools/data/llama32_1b/golden/tables_hw.npz tools/data/llama32_1b/ppl/windows_300.npy <out> cuda 300 6
```

Writes `nll_<row>.npy` and `summary.json` (results of this page: `tools/data/llama32_1b/ppl/fwa_1b_300/`, not tracked); about 10 minutes on an RTX 2070.
