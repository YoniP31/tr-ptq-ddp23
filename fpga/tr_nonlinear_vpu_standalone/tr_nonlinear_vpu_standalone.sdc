# -------------------------------------------------------------------------- #
# Timing constraint for the standalone tr_nonlinear_vpu fit (M2).
#
# 6.667 ns (150 MHz) is deliberately tighter than this design is expected to
# close on Cyclone IV E -- the point is to push the fitter rather than let it
# coast, per the task spec. Whether this specific number "passes" doesn't
# matter: the real answer is the post-fit Restricted Fmax reported in
# TimeQuest's Fmax Summary (Slow Model, worst/hottest corner), not whether
# this constraint was met.
#
# No input/output delay constraints: every port is a virtual pin (see the
# .qsf), so there's no real board I/O to model -- only internal reg2reg
# timing is being characterized here, the same convention already used for
# this design's ASIC (Genus) reg2reg reports.
# -------------------------------------------------------------------------- #

create_clock -name clk -period 6.667 [get_ports {clk}]
derive_clock_uncertainty
