# -------------------------------------------------------------------------- #
# Timing constraint for the standalone tr_nonlinear_vpu fit (M2).
#
# Originally 6.667 ns (150 MHz), deliberately tighter than this design was
# expected to close, to push the fitter and find the true Restricted Fmax
# (measured: 64.53 MHz / 64.39 MHz across two runs, Slow 1200mV 100C).
#
# Now set to 15.625 ns (64.0 MHz) -- just below the measured Restricted Fmax
# (a little margin so the Fitter isn't sitting exactly on the edge, where
# run-to-run placement variance could flip a marginal pass back into a small
# violation) -- so PowerPlay Power Analyzer's dynamic-power estimate reflects
# the design actually switching at its own achievable operating frequency,
# not the earlier artificially-tight characterization target.
#
# No input/output delay constraints: every port is a virtual pin (see the
# .qsf), so there's no real board I/O to model -- only internal reg2reg
# timing is being characterized here, the same convention already used for
# this design's ASIC (Genus) reg2reg reports.
# -------------------------------------------------------------------------- #

create_clock -name clk -period 15.625 [get_ports {clk}]
derive_clock_uncertainty
