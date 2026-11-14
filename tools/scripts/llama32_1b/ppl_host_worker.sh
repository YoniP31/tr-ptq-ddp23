#!/bin/bash
# one perplexity window on the host build: ppl_host_worker.sh <out_dir> <index> <token> <token> ...   (run from the repository root)
# results (nll_<index>.bin, log_<index>.txt with stderr and the exit code) go to tools/data/llama32_1b/ppl/<out_dir>.
# LLAMA_HOST selects the binary (default: the standard build; windows longer than 1024 tokens need a build with a longer attention
# scratch: make -C src/ips/pulpenix_sw/host BUILD=build_long EXTRA=-DTR_ATTN_MAX_SEQ=2112 llama, then LLAMA_HOST=.../build_long/llama_host).
out=$1; i=$2; shift 2
D=tools/data/llama32_1b/ppl/$out
BIN=${LLAMA_HOST:-src/ips/pulpenix_sw/host/build/llama_host}
mkdir -p $D
$BIN --ppl tools/data/llama32_1b/fw/model.bin $D/nll_$i.bin "$@" > $D/log_$i.txt 2>&1; echo "rc=$?" >> $D/log_$i.txt
