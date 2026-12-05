#!/usr/bin/env python3
"""The 16-tile pilots for the divider-based ibert_* modules: the testbenches of the tr_* modules (gen.py) with the module, its netlist ports and SDF
replaced; same stimulus, same command sequence. ibert_softmax has no z output."""
import gen

def swap(tb, tr, ib):
    out = tb.replace(gen.netlist_conns(tr), gen.netlist_conns(ib))
    assert tr + " dut (" in out
    return out.replace(tr, ib).replace("#200000", "#2000000")

sm = gen.ded_sm
for a, b in ((" logic signed [7:0] z_o;", ""), (' $fwrite(fo, " z %0d\\n", $signed(z_o));', ' $fwrite(fo, "\\n");')):
    assert a in sm, a
    sm_new = sm.replace(a, b)
    if a.startswith(" logic"):
        conns_tr = gen.netlist_conns("tr_softmax")
    sm = sm_new
sm = sm.replace(gen.netlist_conns("tr_softmax"), gen.netlist_conns("ibert_softmax")).replace("tr_softmax", "ibert_softmax").replace("#200000", "#2000000")
for name, s in (("ibert_rmsnorm", swap(gen.ded_rms, "tr_rmsnorm", "ibert_rmsnorm")), ("ibert_swiglu", swap(gen.ded_sw, "tr_swiglu", "ibert_swiglu")), ("ibert_softmax", sm)):
    open(f"{gen.G}/tb_{name}.sv", "w").write(s)
print("ok")
