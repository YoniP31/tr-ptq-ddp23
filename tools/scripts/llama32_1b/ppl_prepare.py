#!/usr/bin/env python3
"""Perplexity windows: WikiText-2 test text (tools/data/llama32_1b/ppl/wikitext-2-raw/wiki.test.raw, e.g. from the ggml-org/ci mirror
wikitext-2-raw-v1.zip) tokenized with the Llama tokenizer and cut into consecutive windows of N tokens, each starting with BOS
(BOS + N-1 text tokens). Scored tokens per window: positions 2..N-1 (the token after BOS is not scored, see llama_host.c --ppl).

Usage: python3 tools/scripts/llama32_1b/ppl_prepare.py [n_windows] [window_len] [output_name]
Output: tools/data/llama32_1b/ppl/windows.npy (or output_name)  (int32 [n_windows, window_len])
"""
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import models.llama32_1b as M  # noqa: E402

D = os.path.join(ROOT, "tools", "data", "llama32_1b", "ppl")


def main():
    nw = int(sys.argv[1]) if len(sys.argv) > 1 else 32
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 256
    text = open(os.path.join(D, "wikitext-2-raw", "wiki.test.raw"), encoding="utf-8").read()
    tok = M.load_tokenizer()
    ids = tok.encode(text, add_special_tokens=False).ids
    per = n - 1
    nwin = min(nw, len(ids) // per)
    win = np.array([[M.BOS_TOKEN_ID] + ids[i * per:(i + 1) * per] for i in range(nwin)], dtype=np.int32)
    np.save(os.path.join(D, sys.argv[3] if len(sys.argv) > 3 else "windows.npy"), win)
    print(f"{len(ids)} tokens in the test split; {nwin} windows of {n} -> {win.shape}, scored tokens {nwin * (n - 2)}")


if __name__ == "__main__":
    main()
