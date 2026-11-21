# -------------------------------------------------------------------------- #
# Timing constraint for the standalone tr_nonlinear_vpu fit (M2).
#
# Originally 6.667 ns (150 MHz), deliberately tighter than this design was
# expected to close, to push the fitter and find the true Restricted Fmax
# (measured: 64.53 MHz / 64.39 MHz across two runs, Slow 1200mV 100C).
#
# Then 15.625 ns (64.0 MHz), now 16.0 ns (62.5 MHz): about the Restricted Fmax
# of the Llama VPU (62.5 MHz at eed162c, 62.05 MHz at 353d5e4), so PowerPlay
# Power Analyzer's dynamic-power estimate reflects the design switching at its
# own achievable frequency, not an artificially tight characterization target.
# The Fmax Summary, not whether this constraint passes, is the reported number
# (at 353d5e4 the slow 100C corner misses 16.0 ns by 0.12 ns).
#
# No input/output delay constraints: every port is a virtual pin (see the
# .qsf), so there's no real board I/O to model -- only internal reg2reg
# timing is being characterized here, the same convention already used for
# this design's ASIC (Genus) reg2reg reports.
# -------------------------------------------------------------------------- #

create_clock -name clk -period 16.0 [get_ports {clk}]
derive_clock_uncertainty
