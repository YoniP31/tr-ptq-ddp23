#!/bin/bash
# one perplexity window on the host build of a model: host_window.sh <fw_dir> <host_bin> <out_dir> <index> <token> <token> ...   (from the repository root)
fw=$1; bin=$2; out=$3; i=$4; shift 4
mkdir -p $out
$bin --ppl $fw/model.bin $out/nll_$i.bin "$@" > $out/log_$i.txt 2>&1; echo "rc=$?" >> $out/log_$i.txt
