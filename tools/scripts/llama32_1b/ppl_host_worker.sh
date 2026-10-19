#!/bin/bash
# one perplexity window on the host build: ppl_host_worker.sh <index> <token> <token> ...   (run from the repository root)
i=$1; shift
D=tools/data/llama32_1b/ppl
src/ips/pulpenix_sw/host/build/llama_host --ppl tools/data/llama32_1b/fw/model.bin $D/host/nll_$i.bin "$@" > $D/host/log_$i.txt 2> /dev/null
