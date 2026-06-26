#!/usr/bin/env python3
"""
scripts/compare.py -- Generic simulation-vs-reference comparator.

Usage:
    python3 tools/scripts/testgen/compare.py <model> <sim_log> [--tol N]

<model>   name of the test (e.g. vit_block).
<sim_log> simulation log file (or - for stdin).
--tol N   per-element tolerance, default 4.

Reference source (tried in order):
  1. tools/scripts/testgen/gen_<model>.py::reference() -- always in sync with weights.h
  2. tools/data/<model>_ref_out.npy            -- fallback for models without a gen script

Expected log format (printed by the C test):
    [OUT] tok 0: v0 v1 v2 ...
    [OUT] tok 1: v0 v1 ...
"""

import sys, os, re, argparse, importlib.util
import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
SCRIPTS_DIR = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(ROOT, "tools"))


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("model",   help="model name, e.g. vit_block")
    p.add_argument("sim_log", help="simulation log file (or - for stdin)")
    p.add_argument("--tol",   type=int, default=4,
                   help="per-element tolerance (default 4)")
    return p.parse_args()


def load_reference(model):
    """
    Load the expected output for <model>.
    Prefer gen_<model>.reference() so it is always in sync with weights.h.
    Fall back to tools/data/<model>_ref_out.npy.
    """
    gen_path = os.path.join(SCRIPTS_DIR, f"gen_{model}.py")
    if os.path.exists(gen_path):
        spec   = importlib.util.spec_from_file_location(f"gen_{model}", gen_path)
        mod    = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if hasattr(mod, "reference"):
            *_, expected = mod.reference()   # last return value is always expected
            return expected

    npy_path = os.path.join(ROOT, "tools", "data", f"{model}_ref_out.npy")
    if os.path.exists(npy_path):
        return np.load(npy_path)

    sys.exit(f"ERROR: no reference found for '{model}'.\n"
             f"  Tried: {gen_path}\n"
             f"         {npy_path}\n"
             f"  Run: python3 tools/scripts/testgen/gen_{model}.py  first.")


def parse_sim_log(path):
    src = sys.stdin if path == "-" else open(path)
    out = {}
    for line in src:
        m = re.search(r'\[OUT\] tok (\d+): (.+)', line)
        if m:
            out[int(m.group(1))] = np.array(
                list(map(int, m.group(2).split())), dtype=np.int8)
    if path != "-":
        src.close()
    return out


def main():
    args = parse_args()
    ref  = load_reference(args.model)       # (seq_len, dim) int8
    sim  = parse_sim_log(args.sim_log)
    tol  = args.tol
    seq_len, dim = ref.shape

    if not sim:
        sys.exit("ERROR: no [OUT] lines found in simulation log.")

    total_pass = total_fail = 0
    for s in range(seq_len):
        if s not in sim:
            print(f"  MISSING  tok {s}")
            total_fail += dim
            continue
        diff      = np.abs(sim[s].astype(np.int32) - ref[s].astype(np.int32))
        fail_mask = diff > tol
        n_fail    = int(fail_mask.sum())
        n_pass    = dim - n_fail
        total_pass += n_pass
        total_fail += n_fail
        status = "PASS" if n_fail == 0 else "FAIL"
        print(f"  [{status}]  tok {s}: {n_pass}/{dim} within +-{tol}")
        for i in np.where(fail_mask)[0]:
            print(f"           elem[{i}]: got={int(sim[s][i])}  "
                  f"exp={int(ref[s][i])}  diff={int(diff[i])}")

    print(f"\n=== {args.model}: {total_pass} passed, {total_fail} failed "
          f"(tol +-{tol}) ===")
    sys.exit(0 if total_fail == 0 else 1)


if __name__ == "__main__":
    main()