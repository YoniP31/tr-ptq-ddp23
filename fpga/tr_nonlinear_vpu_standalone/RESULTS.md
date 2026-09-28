# Standalone `tr_nonlinear_vpu` FPGA fit — results (M2)

Cyclone IV E EP4CE115F23I7, Quartus Prime 21.1.0 Lite, standalone top level
(virtual pins, no host/bus/controller context).

## Paper text (replaces the "Fmax has not been fitted" gap sentence)

> Fitted standalone, the TR-VPU reaches 64.5 MHz (worst-case corner), giving
> a throughput of 3.07M/2.69M/2.81M vectors/s for GELU/SoftMax/RMSNorm
> (N=8 elements/vector). Standalone resource usage (3,461 LEs) is slightly
> higher than the in-SoC figure (3,193 LEs), since alone the fitter has no
> other SoC logic to share placement/routing boundaries with.

## Numbers

**Fmax:** 64.53 MHz restricted Fmax, worst-case corner = Slow 1200mV 100C
(this part's I7/industrial grade reports 100C/−40C corners rather than the
85C/0C set a commercial-grade part would; 100C is the correct analog of
"worst-case slow/hot corner" here).

| Corner | Setup slack | Fmax |
|---|---|---|
| Slow 1200mV 100C | −8.829 ns | **64.53 MHz** |
| Slow 1200mV −40C | −7.018 ns | 73.1 MHz |
| Fast 1200mV −40C | −0.517 ns | 139.2 MHz |

**Resources (standalone, post-fit):**

| | Standalone | In-SoC |
|---|---|---|
| LEs | 3,461 | 3,193 |
| Registers | 1,020 | — |
| 9-bit multipliers | 56 | — |
| M9K blocks | 0 | — |

**Throughput** (cycles from Table II × 1/64.53 MHz = 15.496 ns/cycle, N=8):

| Operator | Cycles | Time/vector | Vectors/s | Elements/s |
|---|---|---|---|---|
| GELU | 21 | 325.4 ns | 3.07M | 24.6M |
| SoftMax | 24 | 371.9 ns | 2.69M | 21.5M |
| RMSNorm | 23 | 356.4 ns | 2.81M | 22.4M |

**Critical path:** entirely inside `tr_backbone_wrapper`'s unregistered
pre_ln→TR-ln→post_ln stage (`s1_mode_pre_ln`/`s1_vec_in` → `s2_post_ln_reg`),
bottlenecked by `tr_ln_alu`'s linear 16-bit MSB-scan feeding a
dependent variable-width barrel shift — same class of unpipelined chain
found and fixed in `ibert_rmsnorm`/`ibert_softmax` earlier, but here in the
production shared backbone, untouched so far. Flagged, not fixed, since M2
is measurement-only.
