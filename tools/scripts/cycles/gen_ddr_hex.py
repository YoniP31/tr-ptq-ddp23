#!/usr/bin/env python3
"""DDR image of apps/llama_cycles_test (section 2 reads weight tiles from DDR address 0): 2,112 lines of 16 pseudo-random bytes.
The values do not affect the cycle counts; the file only has to exist for +define+SIM_PRELOAD_DDR. Usage: python3 gen_ddr_hex.py"""
import os
import random

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "src", "ips", "pulpenix_sw", "apps", "llama_cycles_test", "ddr_sim_mem.hex")
random.seed(1)
with open(OUT, "w") as f:
    for _ in range(2048 + 64):
        f.write("".join("%02x" % random.randrange(256) for _ in range(16)) + "\n")
print(OUT)
