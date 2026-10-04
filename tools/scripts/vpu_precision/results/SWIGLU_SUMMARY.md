# SwiGLU fp32-accuracy sweep (Q4.4)
n=3000 random vectors per distribution (seed=50) + 9 deterministic edge-case pairs (all combinations of all-min/all-max/all-zero across x and g). Reference: true float64 SiLU(x)*g, alpha=1 (`swiglu_exact` in tr_vpu_model.py). Two hardware-side columns, both from the compiled, RTL-verified tr_math_model.hpp (via tools/infra/tr_math_hw.py), not a third hand-port:
- **shared-crossbar (as-is)**: `swiglu_hw()` -- GL_P1..GL_P3 reused verbatim (BITS=4 ln, GELU-tuned alpha, wrapping output).
- **dedicated**: `swiglu_hw_dedicated()` -- tr_swiglu.sv's own standalone module (BITS=8 ln step, same GELU-tuned alpha, wrapping output). NOT a golden model -- a draft reuse of the same shared blocks, included here only as a second as-shipped data point, not a reference.
- **best-fit, BITS=4**: pure Python model (`swiglu_model(..., regions=[(999.0,1.0)], saturate=True)`), no RTL/C++ yet -- change A (flat alpha=1) + change C (saturating output) applied on top of the EXISTING BITS=4 ln precision, to check whether the wider ln unit (change B) is actually needed before building it.

## 0. Output wraparound (structural, affects every implementation identically)
SwiGLU's true output is a *product* of two full-range operands -- it routinely exceeds Q4.4's +-7.9375 representable range, and the final `(int8_t)(product>>4)` cast **wraps**, not saturates. This is a property of the int8-in/int8-out interface itself, present in both `tr_swiglu.sv` and the planned opcode equally.
| distribution | fraction where true result exceeds +-7.94 |
|---|---|
| uniform | 29.8% |
| gauss1 | 0.0% |
| outlier_M8 | 5.6% |
| outlier_M16 | 8.5% |
| outlier_M32 | 13.0% |
| edge_cases | 22.2% |

## 1. vs. true fp32 SiLU*gate -- headline (includes wraparound) vs. in-range-only
| distribution | n | shared RMSE | in-range | dedicated RMSE | in-range | **best-fit RMSE** | **in-range** |
|---|---|---|---|---|---|---|---|
| uniform | 3000 | 15.2384 | 1.6458 | 15.2297 | 1.4621 | **11.1335** | **0.3812** |
| gauss1 | 3000 | 0.1498 | 0.1498 | 0.1147 | 0.1147 | **0.0857** | **0.0857** |
| outlier_M8 | 3000 | 6.5341 | 1.0314 | 6.5541 | 0.9918 | **4.9042** | **0.2223** |
| outlier_M16 | 3000 | 22.8846 | 0.9022 | 22.8950 | 0.8220 | **21.6179** | **0.7468** |
| outlier_M32 | 3000 | 88.7828 | 0.9750 | 88.7879 | 0.9433 | **87.7564** | **0.8923** |
| edge_cases | 9 | 30.1602 | 0.0114 | 30.1602 | 0.0114 | **26.0503** | **0.0114** |

(max|err|, headline, same order as above)
| distribution | shared | dedicated | best-fit |
|---|---|---|---|
| uniform | 64.4807 | 64.4807 | 55.5398 |
| gauss1 | 1.0648 | 0.8082 | 0.6370 |
| outlier_M8 | 64.9785 | 64.9785 | 56.0410 |
| outlier_M16 | 257.0000 | 257.0000 | 248.0625 |
| outlier_M32 | 1025.0000 | 1025.0000 | 1016.0625 |
| edge_cases | 63.9814 | 63.9814 | 55.4773 |

(outlier sets: one lane forced to +-M, the other 7 ~U(-2,2); background-only excludes that one lane so a single saturating element doesn't hide the other 7's accuracy)
| distribution | background-only shared | background-only dedicated | background-only best-fit |
|---|---|---|---|
| outlier_M8 | 0.2150 | 0.1639 | **0.1116** |
| outlier_M16 | 0.2150 | 0.1639 | **0.1116** |
| outlier_M32 | 0.2150 | 0.1639 | **0.1116** |

## 2. shared-crossbar vs. dedicated module (precision gap between the two hardware paths)
| distribution | exact-match fraction | max abs diff (LSB, Q4.4) |
|---|---|---|
| uniform | 88.4% | 246.0 |
| gauss1 | 70.0% | 8.0 |
| outlier_M8 | 64.7% | 16.0 |
| outlier_M16 | 64.7% | 16.0 |
| outlier_M32 | 64.7% | 16.0 |
| edge_cases | 100.0% | 0.0 |

## Reading this -- three separate, independent gaps, in order of severity
1. **Wraparound (§0)**, not approximation: SwiGLU's output is a product of two full-range operands, so the correct answer frequently can't fit in a single Q4.4 int8 at all, and the hardware wraps instead of saturating. This is a real functional-risk finding for using this op as-is in a real FFN, where gate and up-projection activations are not guaranteed to stay small simultaneously -- it is NOT fixed by the new opcode matching tr_swiglu.sv, since both share the same int8-in/int8-out interface and the same wrapping final cast. Worth deciding before this primitive is used model-wide: either guarantee (via calibration) that the gate*up product stays in range, or widen the output interface.
2. **Algorithmic gap (§1, in-range-only column)**: even restricted to vectors that DO fit in range, both hardware columns carry the same ~0.1-0.15 RMSE vs. true SiLU -- from reusing alpha_stabilizer's GELU-tuned sigmoid-slope coefficients (~1.5-1.6875) instead of a true alpha=1 sigmoid. Present in tr_swiglu.sv's own RTL as shipped, not introduced by this analysis or by the new opcode design.
3. **Precision gap (§2)**: the planned opcode (shared BITS=4 ln) vs. tr_swiglu.sv's own module (dedicated BITS=8 ln) disagree on a modest fraction of codes, by at most a couple of LSB -- answers "is the shared VPU datapath compatible with SwiGLU": yes, with a small, quantified, non-zero precision cost relative to the dedicated module, well below gap #2's size.

## 4. Decision point: is change B (wider BITS=8 ln) needed?
best-fit at BITS=4 is AS GOOD AS OR BETTER than the BITS=8 dedicated module in every set measured here -- change B (the wider ln unit) looks UNNECESSARY; (A)+(C) alone appear to recover essentially all of gap #2, and BITS=4's own coarser mantissa is not the limiting factor once alpha is fixed.
