#!/bin/bash
# one perplexity window on the host build of the HW2 firmware: ppl_host_worker_hw2.sh <index> <token> <token> ...   (run from the repository root)
# results go to tools/data/llama32_1b/ppl/host_hw2 (the earlier 8-bit-code results in ppl/host are kept)
i=$1; shift
D=tools/data/llama32_1b/ppl
mkdir -p $D/host_hw2
src/ips/pulpenix_sw/host/build/llama_host --ppl tools/data/llama32_1b/fw/model.bin $D/host_hw2/nll_$i.bin "$@" > $D/host_hw2/log_$i.txt 2> /dev/null
