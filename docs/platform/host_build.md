# Host build of the firmware

Scope: running the Llama firmware natively on the host against a software model of the accelerator. Audience: firmware and verification
engineers. Status: current.

RTL simulation of the real model is far too slow (about 17 hours per layer and token, see [Speed](#speed)). The host build compiles the
**same firmware sources** (`tr_tensor.c`, `tr_llama.c`, `tr_attn_int.h`) with `-DTR_HOST_MODEL` and replaces only the hardware access:

| Piece | Where | What it does |
|---|---|---|
| `tr_host_model.h` | `src/ips/pulpenix_sw/host/` | defines `_TCM`, `XLR2_REG` and `XLR2_FIRE()` on plain arrays (two SRAMs of 256 lines, 32 registers) |
| `tr_host_model.cpp` | same | executes the commands (`0x01`, `0x04` plain and raw, `0x05` to `0x0C`) with the bit-exact golden models of `tr_math_model.hpp`; file-backed DDR with the `ddr_lib` calls |
| `include/` | same | host stand-ins for `ddp23_libs.h`, `ddr_lib.h`, `bm_printf.h` |
| `llama_host.c` | same | driver for the real model: embedding, 16 layers per token with the KV cache, final norm, LM head |

The float32 operations are IEEE with `-ffp-contract=off`, like the RV32 soft-float of the target, so results are bit-identical.

## Commands

```sh
cd src/ips/pulpenix_sw/host
make test      # builds the firmware tests natively and runs them
make llama     # builds build/llama_host
build/llama_host <model.bin> <logits.bin|-> <token> <token> ...    # first token BOS
```

`model.bin` comes from `tools/scripts/llama32_1b/export_fw_model.py` (after `calibrate_fw.py`); tokenization stays in Python.

## What it verifies

- `make test` runs the eight firmware tests that also run in RTL simulation (`llama_rmsnorm_test`, `llama_swiglu_test`, `llama_softmax_test`,
  `llama_attn_test`, `llama_attention_test`, `matmul_raw_test`, `llama_layer_test`, `llama_layer_ddr_test`) and they pass with the same expected data.
  That ties the software model to the RTL.
- `llama_host` on the real model reproduces `tools/models/fw_model.py` exactly: for "The capital of France is" all 128,256 logits are
  bit-identical, the next token is ' Paris'. `tools/scripts/llama32_1b/eval_fw_e2e.py` gives mean correlation 0.9714 against fp16 over the four
  end-to-end prompts, 4 of 4 next tokens.
- Real dimensions: RMSNorm over 2048, SwiGLU over 8192, the 896-column contraction chunks, DDR addressing, GQA with 32 query and 8 kv heads.

Not covered: the compiled RISC-V binary (soft-float library, stack, TCM budget) and cycle counts. The mini tests in RTL simulation cover the same
source on the real core; the memory budget of the real-size build still needs a link-map check.

## Speed

Measured in RTL simulation ([cycle counts](../llama/cycle-counts.md)): 101 cycles per 4 x 8 weight tile from TCM and 233 from DDR at Llama sizes, almost all
of it the CPU staging the tile (the MAC array is busy about 4 cycles per tile). A Llama-3.2-1B layer is about 1.9 million tiles, about 475 million cycles per
layer and token with the soft-float work; the simulator runs about 8,000 to 10,000 cycles per second, so a full-size layer would take most of a day to simulate.
The host build takes about 3 s per token for all 16 layers.
