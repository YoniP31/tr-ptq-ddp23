#!/usr/bin/env python3
"""Operands of the dot_product_engine pilot: Llama-3.2-1B layer 8 gate_proj rows 0..7 (int8, from the firmware model image) and the pre-MLP norm output of
layer 8, token 1 (oracle file, quantized with max/127); writes dot_a.hex, dot_b.hex and the exact int32 reference dot_ref.txt. Run from the repository root."""
import json
import numpy as np
G = "/project/test_project/users/yonatap/ws/TR-PTQ_runs/gls"
D = "tools/data/llama32_1b/"
j = json.load(open(D + "fw/model_layout.json"))
W = np.fromfile(D + "fw/model.bin", dtype=np.int8, count=8 * 2048, offset=j["layer_offsets"][8] + j["layer_fields"]["wg"]).reshape(8, 2048)
x = np.load(D + "oracle/layers_p0.npz")["L8_xn2"][1]
xq = np.clip(np.round(x / (np.abs(x).max() / 127)), -128, 127).astype(np.int8)
with open(G + "/dot_a.hex", "w") as f:           # per beat: 32 weights, row-major (4 rows x 8 columns)
    for rt in range(2):
        for ct in range(256):
            for v in W[4 * rt:4 * rt + 4, 8 * ct:8 * ct + 8].reshape(-1):
                f.write("%02x\n" % (int(v) & 255))
open(G + "/dot_b.hex", "w").write("".join("%02x\n" % (int(v) & 255) for v in xq))
ref = W.astype(np.int64) @ xq.astype(np.int64)
open(G + "/dot_ref.txt", "w").write("".join("y %d %d %d %d\n" % tuple(ref[4 * rt:4 * rt + 4]) for rt in range(2)))
