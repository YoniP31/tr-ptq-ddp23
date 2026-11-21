#!/usr/bin/env python3
"""Statistics of the RMSNorm inputs through the all-exact dataflow: per layer and site, the fraction of rows whose max|x|/rms exceeds the Q5.7 code range (15.99,
the clip of the 12-bit output code before gamma) and 8, the largest ratio, and quantiles of the row rms. probe_rms.py <fw> <tables> <windows> <n> <out.json> [device] [--stream]"""
import json, os, sys
import numpy as np, torch
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "models"))
import fw_torch as T
a = [x for x in sys.argv[1:] if not x.startswith("--")]
fw, tb, wf, n, out = a[:5]; dev = a[5] if len(a) > 5 else "cuda"
m = T.Model(fw, tb, dev, stream="--stream" in sys.argv)
m.probe = {}
m.nll_all(torch.from_numpy(np.load(wf).astype(np.int64)[:int(n)]), T.Ops("exact", "exact", "fp"), 2, head=False)
res = {}
for (L, site), p in sorted(m.probe.items()):
    q = torch.cat(p["rmsq"]).numpy()
    res[f"{L}.{site}"] = dict(rows=p["n"], clip_frac=p["clip"] / p["n"], gt8_frac=p["gt8"] / p["n"], max_ratio=p["max"], rms_q50=float(np.quantile(q, .5)), rms_q99=float(np.quantile(q, .99)), rms_max=float(q.max()))
json.dump(res, open(out, "w"), indent=1)
for k, v in res.items():
    print(k, {a_: round(b, 4) for a_, b in v.items()})
