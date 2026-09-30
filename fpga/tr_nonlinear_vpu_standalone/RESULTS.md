# Standalone `tr_nonlinear_vpu` FPGA fit — results (M2)

Cyclone IV E EP4CE115F23I7, Quartus Prime 21.1.0 Lite, standalone top level
(virtual pins, no host/bus/controller context).

## Paper text (replaces the "Fmax has not been fitted" gap sentence)

> Fitted standalone, the TR-VPU reaches 65.8 MHz (worst-case corner), giving
> a throughput of 3.14M/2.74M/2.86M vectors/s for GELU/SoftMax/RMSNorm
> (N=8 elements/vector), at 40.2 mW core dynamic + 99.0 mW core static power.
> Standalone resource usage (3,434 LEs) is close to the in-SoC figure
> (3,193 LEs), the small difference coming from the fitter having no other
> SoC logic to share placement/routing boundaries with.

## Numbers

**Fmax:** 65.84 MHz restricted Fmax, worst-case corner = Slow 1200mV 100C
(this part's I7/industrial grade reports 100C/−40C corners rather than the
85C/0C set a commercial-grade part would; 100C is the correct analog of
"worst-case slow/hot corner" here). Measured with the constraint set to
15.625 ns (64.0 MHz, just under the previously-measured Fmax) rather than
the original deliberately-tight 150 MHz characterization target — closes
cleanly now (+0.437 ns worst setup slack), unlike the earlier run.

| Run | Constraint | Setup slack | Restricted Fmax |
|---|---|---|---|
| Original (characterization) | 150 MHz | −8.829 ns | 64.53 MHz |
| After `tr_ln_alu` fix, same constraint | 150 MHz | −8.864 ns | 64.39 MHz |
| After `tr_ln_alu` fix, realistic constraint | 64 MHz | **+0.437 ns** | **65.84 MHz** |

**Resources (standalone, post-fit):**

| | Standalone | In-SoC |
|---|---|---|
| LEs | 3,434 | 3,193 |
| Registers | 1,020 | — |
| 9-bit multipliers | 56 | — |
| M9K blocks | 0 | — |

**Throughput** (cycles from Table II × 1/65.84 MHz = 15.189 ns/cycle, N=8):

| Operator | Cycles | Time/vector | Vectors/s | Elements/s |
|---|---|---|---|---|
| GELU | 21 | 319.0 ns | 3.14M | 25.1M |
| SoftMax | 24 | 364.5 ns | 2.74M | 21.9M |
| RMSNorm | 23 | 349.3 ns | 2.86M | 22.9M |

**Power** (PowerPlay, vectorless estimate — **Confidence: Low**, no real
toggle-rate/VCD data; only Core Static/leakage is trustworthy at this
confidence level, Core Dynamic is a default-12.5%-toggle-rate guess):

| | Value |
|---|---|
| Total Thermal Power | 169.73 mW |
| Core Dynamic | 40.23 mW |
| Core Static (leakage) | 98.97 mW |
| I/O | 30.53 mW |

Junction temperature for this power run was **auto-computed at 26.3°C**
(from a 25°C ambient assumption), not the 100°C used for the Fmax/timing
corner above — leakage especially is strongly temperature-dependent, so the
98.97 mW static figure is a "typical ambient" number, not a worst-case-hot
one; don't directly compare it to anything characterized at 100°C without
re-running power at that junction temperature explicitly.

Biggest dynamic-power contributor by far is `tr_backbone_wrapper` (the
shared log/exp pipeline): 18.39 mW, ~46% of the design's total core
hierarchy power — more than `mac_array_engine` (5.60 mW) and
`vec_mul_array_engine` (3.69 mW) combined. Within the backbone, all 8
`tr_ln_alu` lanes together are ~5.43 mW (a modest, not dominant, share) —
worth noting this is a *different* hotspot than the timing critical path
below: `tr_ln_alu` was the timing bottleneck, but `post_ln_modifier`
(1.95 mW) plus the wrapper's own interconnect/pipeline overhead account for
more of the backbone's power than `tr_ln_alu` does.

**Critical path (root cause of the original violation, now fixed):** was
entirely inside `tr_backbone_wrapper`'s unregistered pre_ln→TR-ln→post_ln
stage (`s1_mode_pre_ln`/`s1_vec_in` → `s2_post_ln_reg`), bottlenecked by
`tr_ln_alu`'s linear 16-bit MSB-scan feeding a dependent variable-width
barrel shift — same class of unpipelined chain already fixed in
`ibert_rmsnorm`/`ibert_softmax`, applied here to the production shared
backbone (commit `4f09ad7` in `tr_ptq`). Detailed path analysis at the time
showed the MSB-scan/shift portion at ~2.7 ns of the ~14.4 ns path, with the
rest spread across `tr_ln_alu`'s own downstream arithmetic (~4.2 ns,
inherently serial, not a coding-pattern fix), `pre_ln_modifier`'s adder,
and two muxes — note the constraint was *also* loosened to a realistic
target in the same run that showed closure, so the fix's isolated
contribution to Fmax specifically (vs. the more realistic constraint) isn't
cleanly separable from this data alone; what's confirmed is the design now
closes with margin at its real operating frequency.
