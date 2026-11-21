#!/usr/bin/env python3
"""fw_torch nll of the first n windows with the hardware ops, for comparison with the host build: torch_windows.py <fw> <tables> <windows.npy> <n> <out.npy> [device]"""
import os, sys
import numpy as np, torch
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "models"))
import fw_torch as T
fw, tb, wf, n, out = sys.argv[1:6]
dev = sys.argv[6] if len(sys.argv) > 6 else "cpu"
win = np.load(wf).astype(np.int64)[:int(n)]
m = T.Model(fw, tb, dev)
np.save(out, m.nll_all(torch.from_numpy(win), T.Ops("hw", "hw", "hw"), 1))
