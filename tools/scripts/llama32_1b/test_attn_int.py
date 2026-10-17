#!/usr/bin/env python3
"""Host test: the C integer attention helpers (apps/libs/tr_tensor_lib/tr_attn_int.h) against tools/models/attn_int.py.
Compiles the header with gcc into a temporary shared library and compares codes, lse and rescale factors on random inputs.
Usage: python3 tools/scripts/llama32_1b/test_attn_int.py
"""
import ctypes
import os
import subprocess
import sys
import tempfile

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from models import attn_int as A  # noqa: E402

LIB = os.path.join(ROOT, "src", "ips", "pulpenix_sw", "apps", "libs", "tr_tensor_lib")
SHIM = '''
#include "tr_attn_int.h"
void t_codes(const int32_t *acc, int n, int32_t mult, int8_t *code) { tr_attn_codes(acc, n, mult, code); }
int t_combine(const int8_t *z, const uint8_t *live, int T, uint32_t *resc) { return tr_attn_combine(z, live, T, resc); }
int32_t t_ln(uint32_t s) { return tr_attn_ln_q12(s); }
'''


def main():
    d = tempfile.mkdtemp()
    src, so = os.path.join(d, "shim.c"), os.path.join(d, "shim.so")
    open(src, "w").write(SHIM)
    subprocess.run(["gcc", "-O2", "-shared", "-fPIC", f"-I{LIB}", src, "-o", so], check=True)
    lib = ctypes.CDLL(so)
    rng = np.random.default_rng(0)
    bad = 0
    for s in list(range(1, 3000, 13)) + [65536, 1 << 20, 123456789, (1 << 32) - 1]:
        bad += int(lib.t_ln(ctypes.c_uint32(s)) != A.ln_q12(s))
    for _ in range(300):
        n = int(rng.integers(1, 700))
        acc = rng.integers(-300000, 300000, n).astype(np.int32)
        mult = int(rng.integers(200, 40000))
        code = np.zeros(n, dtype=np.int8)
        lib.t_codes(acc.ctypes.data_as(ctypes.c_void_p), n, mult, code.ctypes.data_as(ctypes.c_void_p))
        ref = A.codes(acc.astype(np.int64), np.ones(n, dtype=bool), mult)
        bad += int(not np.array_equal(code, ref))
        T = int(rng.integers(1, 120))
        z = rng.integers(-128, 128, T).astype(np.int8)
        live = rng.random(T) < 0.8
        live[rng.integers(0, T)] = True
        resc = np.zeros(T, dtype=np.uint32)
        lse = lib.t_combine(z.ctypes.data_as(ctypes.c_void_p), live.astype(np.uint8).ctypes.data_as(ctypes.c_void_p), T,
                            resc.ctypes.data_as(ctypes.c_void_p))
        lse_r, resc_r = A.combine(z, live)
        bad += int(lse != lse_r or not np.array_equal(resc.astype(np.int64), resc_r))
    print("mismatches:", bad)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
