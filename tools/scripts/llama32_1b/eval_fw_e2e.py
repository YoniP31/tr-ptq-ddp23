#!/usr/bin/env python3
"""End-to-end check of the firmware dataflow on the real model: logits of the next token for the E2E prompts, through tools/models/fw_model.py
(reads the DDR image from export_fw_model.py), against the fp16 model. Prints correlation, relative RMSE, top-5 overlap and next-token match
like e2e_eval.py, whose RECOMMENDED configuration (float glue, dynamic scales) is the reference for what the VPU operators alone cost.

Usage: python3 tools/scripts/llama32_1b/eval_fw_e2e.py [n_prompts]
"""
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools")); sys.path.insert(0, os.path.join(ROOT, "tools", "scripts", "vpu_precision")); sys.path.insert(0, HERE)
import torch  # noqa: E402
from safetensors import safe_open  # noqa: E402
from e2e_eval import fp16_logits  # noqa: E402
from prompts import E2E_PROMPTS  # noqa: E402
import models.llama32_1b as M  # noqa: E402
import models.fw_model as FW  # noqa: E402
from models import vpu_softmax_attn as VA  # noqa: E402

LN16 = np.load(os.path.join(ROOT, "tools", "data", "llama32_1b", "golden", "golden_vectors.npz"), allow_pickle=True)["ln16"]


def tile(x8):
    p, z = VA.softmax_hw_ex_vec(x8[None], LN16)
    return p[0], int(z[0])


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else len(E2E_PROMPTS)
    tok = M.load_tokenizer()
    with safe_open(os.path.join(M.CKPT_FP16, "model.safetensors"), framework="pt") as f:
        embed16 = f.get_tensor("model.embed_tokens.weight").float().numpy(); fnorm16 = f.get_tensor("model.norm.weight").float().numpy()
    w16 = [M.load_layer_weights(L, M.CKPT_FP16) for L in range(M.N_LAYERS)]
    model = FW.Model()
    rows = []
    for prompt in E2E_PROMPTS[:n]:
        ids = M.tokenize(tok, prompt)
        l16 = fp16_logits(ids, w16, embed16, fnorm16); tid = int(np.argmax(l16))
        t0 = time.time(); lg = model.logits(ids, tile).astype(np.float64); nid = int(np.argmax(lg))
        c = float(np.corrcoef(lg, l16)[0, 1]); rr = float(np.sqrt(np.mean((lg - l16) ** 2)) / np.sqrt(np.mean(l16 ** 2)))
        t5 = len(set(np.argsort(lg)[-5:]) & set(np.argsort(l16)[-5:]))
        rows.append((c, rr, t5, nid == tid))
        print(f"{prompt!r}: corr={c:.4f} logit_rel_rmse={rr:.3f} top5={t5}/5 next={tok.decode([nid])!r} fp16={tok.decode([tid])!r} match={nid == tid} ({time.time()-t0:.0f}s)", flush=True)
    r = np.array(rows, dtype=float)
    print(f"mean over {len(r)} prompts: corr {r[:,0].mean():.4f}  logit_rel_rmse {r[:,1].mean():.3f}  top5 {r[:,2].mean():.1f}  token matches {int(r[:,3].sum())}/{len(r)}")


if __name__ == "__main__":
    main()
