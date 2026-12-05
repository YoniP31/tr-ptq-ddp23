#!/usr/bin/env python3
"""Operands of the dot_product_engine pilot: Llama-3.2-1B layer 8 gate_proj rows 0..7 (int8, from the firmware model image tools/data/llama32_1b/fw/) and one
int8 activation vector (dot_b.hex next to this script: the pre-MLP norm output of layer 8, token 1 of a test prompt, quantized with max/127); writes
dot_a.hex, dot_b.hex and the exact int32 reference dot_ref.txt into the pilot folder. Run from the repository root."""
import json
import os
import numpy as np
G = "/project/test_project/users/yonatap/ws/TR-PTQ_runs/gls"
D = "tools/data/llama32_1b/"
j = json.load(open(D + "fw/model_layout.json"))
W = np.fromfile(D + "fw/model.bin", dtype=np.int8, count=8 * 2048, offset=j["layer_offsets"][8] + j["layer_fields"]["wg"]).reshape(8, 2048)
xq = np.array([int(v, 16) for v in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dot_b.hex")).read().split()], dtype=np.uint8).view(np.int8)
with open(G + "/dot_a.hex", "w") as f:           # per beat: 32 weights, row-major (4 rows x 8 columns)
    for rt in range(2):
        for ct in range(256):
            for v in W[4 * rt:4 * rt + 4, 8 * ct:8 * ct + 8].reshape(-1):
                f.write("%02x\n" % (int(v) & 255))
open(G + "/dot_b.hex", "w").write("".join("%02x\n" % (int(v) & 255) for v in xq))
ref = W.astype(np.int64) @ xq.astype(np.int64)
open(G + "/dot_ref.txt", "w").write("".join("y %d %d %d %d\n" % tuple(ref[4 * rt:4 * rt + 4]) for rt in range(2)))
