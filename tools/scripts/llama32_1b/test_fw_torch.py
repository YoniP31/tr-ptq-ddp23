#!/usr/bin/env python3
"""fw_torch (ops all 'hw') against the per-token numpy predictor fw_model.py on a short prompt: the logits of the last position must be
bit-identical. Usage: python3 tools/scripts/llama32_1b/test_fw_torch.py [n_tokens] [recommended|hw2]"""
import os
import sys

import numpy as np
import torch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision"))
import models.fw_model as FW  # noqa: E402
import models.fw_torch as T  # noqa: E402
import models.vpu_softmax_attn as VA  # noqa: E402

G = os.path.join(ROOT, "tools", "data", "llama32_1b")


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 12
    ids = np.load(os.path.join(G, "ppl", "windows.npy"))[0, :n].astype(np.int64)
    name = sys.argv[2] if len(sys.argv) > 2 else "recommended"
    K = {"recommended": FW.LF.O.RECOMMENDED, "hw2": FW.LF.O.HW2}[name]
    tb = os.path.join(G, "golden", f"tables_{name}.npz")
    ln16 = np.load(tb)["ln16"]

    def tile(x8):
        p, z = VA.softmax_hw_ex_vec(x8[None], ln16)
        return p[0], int(z[0])

    ref = FW.Model().logits(list(ids), tile, K)
    m = T.Model(os.path.join(G, "fw"), tb, "cpu")
    ops = T.Ops("hw", "hw", "hw")
    x = m.hidden_states(torch.from_numpy(ids)[None], ops)
    out = m.logits(x[:, -1:], ops)[0].numpy()
    d = np.abs(out - ref)
    print(f"{name}, {n} tokens: max |diff| {d.max():.3g}, bit-identical logits {np.array_equal(out.view(np.uint32), ref.view(np.uint32))}, "
          f"argmax {int(out.argmax())} vs {int(ref.argmax())}")


if __name__ == "__main__":
    main()
