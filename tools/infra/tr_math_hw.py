"""
infra/tr_math_hw.py — Python entry point to the single, unified, RTL-verified
hardware math model (src/ips/tr_ptq/emulation/tr_math_model.hpp).

Why this exists: cpu_math_model.cpp is the golden model verify_block.py checks
against real RTL (xrun). Before this module, Python-side references (rmsnorm.py,
infra/quant.py) were SEPARATE hand-ported reimplementations of the same
hardware — and one of them (gelu_int8) had silently drifted from the real
hardware (wrong shape AND wrong fixed-point scale; see docs/platform/known_issues.md).
This module makes Python call the EXACT SAME compiled code cpu_math_model.cpp
uses, via a small ctypes shared library, so there is exactly one implementation
of each op instead of parallel ports that can drift.

Auto-builds libtr_math_model.so on first import if missing/stale.
"""
import ctypes
import os
import subprocess
import numpy as np

_EMU_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..",
    "src", "ips", "tr_ptq", "emulation"))
_SO_PATH = os.path.join(_EMU_DIR, "libtr_math_model.so")
_SRC_PATH = os.path.join(_EMU_DIR, "tr_math_model_capi.cpp")
_HDR_PATH = os.path.join(_EMU_DIR, "tr_math_model.hpp")
_CUH_PATH = os.path.join(_EMU_DIR, "stable_code", "mrcp_quant", "optimized_layers", "common", "tr_math.cuh")


def _ensure_built():
    if (os.path.exists(_SO_PATH)
            and os.path.getmtime(_SO_PATH) > os.path.getmtime(_SRC_PATH)
            and os.path.getmtime(_SO_PATH) > os.path.getmtime(_HDR_PATH)
            and os.path.getmtime(_SO_PATH) > os.path.getmtime(_CUH_PATH)):
        return
    mock_cuda_dir = os.path.join(_EMU_DIR, "mock_cuda")
    os.makedirs(mock_cuda_dir, exist_ok=True)
    with open(os.path.join(mock_cuda_dir, "cuda_runtime.h"), "w") as f:
        f.write("// Auto-generated dummy file\n")
    math_include_dir = os.path.join(
        _EMU_DIR, "stable_code", "mrcp_quant", "optimized_layers", "common")
    cmd = ["g++", "-O2", "-std=c++17", "-shared", "-fPIC",
          f"-I{math_include_dir}", f"-I{mock_cuda_dir}",
          _SRC_PATH, "-o", _SO_PATH]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Failed to build {_SO_PATH}:\n{result.stderr}")


_ensure_built()
_lib = ctypes.CDLL(_SO_PATH)

_i8p = ctypes.POINTER(ctypes.c_int8)
_i32p = ctypes.POINTER(ctypes.c_int32)
_i64p = ctypes.POINTER(ctypes.c_int64)

_lib.tr_hw_rmsnorm.argtypes = [_i8p, _i8p]
_lib.tr_hw_rmsnorm.restype = None
_lib.tr_hw_rmsnorm_batch.argtypes = [_i8p, _i8p, ctypes.c_int32]
_lib.tr_hw_rmsnorm_batch.restype = None

_lib.tr_hw_rmsnorm_signguard_fixed.argtypes = [_i8p, _i8p]
_lib.tr_hw_rmsnorm_signguard_fixed.restype = None
_lib.tr_hw_rmsnorm_signguard_fixed_batch.argtypes = [_i8p, _i8p, ctypes.c_int32]
_lib.tr_hw_rmsnorm_signguard_fixed_batch.restype = None

_lib.tr_hw_gelu.argtypes = [_i8p, _i8p]
_lib.tr_hw_gelu.restype = None
_lib.tr_hw_gelu_batch.argtypes = [_i8p, _i8p, ctypes.c_int32]
_lib.tr_hw_gelu_batch.restype = None

_lib.tr_hw_swiglu.argtypes = [_i8p, _i8p, _i8p]
_lib.tr_hw_swiglu.restype = None
_lib.tr_hw_swiglu_batch.argtypes = [_i8p, _i8p, _i8p, ctypes.c_int32]
_lib.tr_hw_swiglu_batch.restype = None
_lib.tr_hw_swiglu_dedicated_batch.argtypes = [_i8p, _i8p, _i8p, ctypes.c_int32]
_lib.tr_hw_swiglu_dedicated_batch.restype = None
_lib.tr_hw_swiglu_bestfit_batch.argtypes = [_i8p, _i8p, _i8p, ctypes.c_int32]
_lib.tr_hw_swiglu_bestfit_batch.restype = None

_u8p = ctypes.POINTER(ctypes.c_uint8)
_lib.tr_hw_softmax.argtypes = [_i8p, _u8p]
_lib.tr_hw_softmax.restype = None
_lib.tr_hw_softmax_batch.argtypes = [_i8p, _u8p, ctypes.c_int32]
_lib.tr_hw_softmax_batch.restype = None
_lib.tr_hw_softmax_ex.argtypes = [_i8p, _u8p, _i8p]
_lib.tr_hw_softmax_ex.restype = None

_lib.tr_hw_quant.argtypes = [ctypes.c_int64, ctypes.c_int32, ctypes.c_int32]
_lib.tr_hw_quant.restype = ctypes.c_int8
_lib.tr_hw_quant_batch.argtypes = [_i64p, ctypes.c_int32, ctypes.c_int32, _i8p, ctypes.c_int32]
_lib.tr_hw_quant_batch.restype = None

_lib.tr_hw_matmul.argtypes = [_i8p, _i8p, _i32p, ctypes.c_int32, ctypes.c_int32, _i8p]
_lib.tr_hw_matmul.restype = None

_lib.tr_hw_ln4.argtypes = [ctypes.c_int32]
_lib.tr_hw_ln4.restype = ctypes.c_int32
_lib.tr_hw_exp_backbone.argtypes = [ctypes.c_int8]
_lib.tr_hw_exp_backbone.restype = ctypes.c_int32


def _i8_ptr(arr: np.ndarray):
    return arr.ctypes.data_as(_i8p)


def _u8_ptr(arr: np.ndarray):
    return arr.ctypes.data_as(_u8p)


def rmsnorm_hw(x: np.ndarray) -> np.ndarray:
    """Bit-accurate hardware VPU RMSNorm over N=8 elements. x:(8,) int8 -> (8,) int8."""
    x = np.ascontiguousarray(x, dtype=np.int8)
    assert x.shape == (8,), "Hardware RMSNorm is designed for exactly N=8 elements"
    out = np.empty(8, dtype=np.int8)
    _lib.tr_hw_rmsnorm(_i8_ptr(x), _i8_ptr(out))
    return out


def rmsnorm_hw_batch(x: np.ndarray) -> np.ndarray:
    """Vectorised rmsnorm_hw: x:(n,8) or (n*8,) int8 -> same shape, one native call."""
    orig_shape = x.shape
    x = np.ascontiguousarray(x, dtype=np.int8).reshape(-1)
    assert x.size % 8 == 0
    n_groups = x.size // 8
    out = np.empty_like(x)
    _lib.tr_hw_rmsnorm_batch(_i8_ptr(x), _i8_ptr(out), n_groups)
    return out.reshape(orig_shape)


def softmax_hw(x: np.ndarray) -> np.ndarray:
    """Bit-accurate hardware VPU softmax over N=8 elements -- the real
    RTL-verified SM_P1..SM_P4 FSM (tr_soc_ctrl_int.sv, CMD=0x01), sharing the
    same exp/ln backbone as gelu_hw/rmsnorm_hw. NOT infra/quant.py's
    softmax_row(), which is a separate, hand-written CPU/firmware model with
    no RTL backing. Input is Q4.4 (same fixed domain as gelu_hw, real range
    +-8), NOT raw-int8 nats -- it shares gelu_hw's tr_exp_alu_product_raw
    backbone, which always interprets its argument as Q4.4.
    x:(8,) int8 -> (8,) uint8 in [0,255] (Q0.8 unsigned -- softmax outputs
    are always in [0,1], so the full byte is spent as fraction)."""
    x = np.ascontiguousarray(x, dtype=np.int8)
    assert x.shape == (8,), "Hardware softmax (SM_P1..SM_P4) is designed for exactly N=8 elements"
    out = np.empty(8, dtype=np.uint8)
    _lib.tr_hw_softmax(_i8_ptr(x), _u8_ptr(out))
    return out


def softmax_hw_batch(x: np.ndarray) -> np.ndarray:
    """Vectorised softmax_hw: x:(n,8) or (n*8,) int8 -> same shape uint8, one native call."""
    orig_shape = x.shape
    x = np.ascontiguousarray(x, dtype=np.int8).reshape(-1)
    assert x.size % 8 == 0
    n_groups = x.size // 8
    out = np.empty(x.size, dtype=np.uint8)
    _lib.tr_hw_softmax_batch(_i8_ptr(x), _u8_ptr(out), n_groups)
    return out.reshape(orig_shape)


def softmax_hw_ex(x: np.ndarray):
    """softmax_hw() plus z (int8): the tile's internal log-partition value
    (max_x + ln(S), SM_P4's sub_val2). Modeling-only extension for composing
    a streaming/multi-tile softmax on top of this fixed-N=8 primitive -- see
    tr_math_model.hpp's softmax_hw_model_ex() comment. Returns (out, z)."""
    x = np.ascontiguousarray(x, dtype=np.int8)
    assert x.shape == (8,)
    out = np.empty(8, dtype=np.uint8)
    z = ctypes.c_int8(0)
    _lib.tr_hw_softmax_ex(_i8_ptr(x), _u8_ptr(out), ctypes.byref(z))
    return out, int(z.value)


def rmsnorm_hw_signguard_fixed(x: np.ndarray) -> np.ndarray:
    """PROPOSED FIX, not real hardware -- see tr_math_model.hpp's
    rmsnorm_hw_model_signguard_fixed() comment. Same interface as
    rmsnorm_hw(). x:(8,) int8 -> (8,) int8."""
    x = np.ascontiguousarray(x, dtype=np.int8)
    assert x.shape == (8,)
    out = np.empty(8, dtype=np.int8)
    _lib.tr_hw_rmsnorm_signguard_fixed(_i8_ptr(x), _i8_ptr(out))
    return out


def rmsnorm_hw_signguard_fixed_batch(x: np.ndarray) -> np.ndarray:
    """Vectorised rmsnorm_hw_signguard_fixed."""
    orig_shape = x.shape
    x = np.ascontiguousarray(x, dtype=np.int8).reshape(-1)
    assert x.size % 8 == 0
    n_groups = x.size // 8
    out = np.empty_like(x)
    _lib.tr_hw_rmsnorm_signguard_fixed_batch(_i8_ptr(x), _i8_ptr(out), n_groups)
    return out.reshape(orig_shape)


def gelu_hw(x) -> np.ndarray:
    """Bit-accurate hardware VPU GELU. x: any-length int8 array -> same shape int8.
    Purely element-wise (no cross-lane coupling)."""
    orig_shape = np.asarray(x).shape
    x = np.ascontiguousarray(x, dtype=np.int8).reshape(-1)
    out = np.empty_like(x)
    _lib.tr_hw_gelu_batch(_i8_ptr(x), _i8_ptr(out), x.size)
    return out.reshape(orig_shape) if orig_shape else out[0]


def swiglu_hw(x, g) -> np.ndarray:
    """Bit-accurate hardware SwiGLU AT THE SHARED-CROSSBAR PRECISION -- i.e.
    the sequence tr_soc_ctrl_int's planned SW_P1..P4 opcode (GL_P1..GL_P3's
    silu stage + one SS gate-multiply) would produce, NOT tr_swiglu.sv's
    standalone module (that module's own ln sub-step uses BITS=8, wider than
    this BITS=4 crossbar precision -- 31/256 int8 inputs differ by up to 2
    LSB; see tr_math_model.hpp's silu_hw_scalar comment). Also note: the
    sigmoid here is sigmoid(alpha_stabilizer(x)), a GELU-tuned approximation
    (alpha ~1.5-1.6875), NOT sigmoid(x) -- true SiLU has alpha=1. Compare
    against swiglu_exact() in tools/scripts/vpu_precision/tr_vpu_model.py to
    see both gaps quantified.
    x, g: any-length int8 arrays, same shape -> same shape int8."""
    orig_shape = np.asarray(x).shape
    x = np.ascontiguousarray(x, dtype=np.int8).reshape(-1)
    g = np.ascontiguousarray(g, dtype=np.int8).reshape(-1)
    assert x.shape == g.shape
    out = np.empty_like(x)
    _lib.tr_hw_swiglu_batch(_i8_ptr(x), _i8_ptr(g), _i8_ptr(out), x.size)
    return out.reshape(orig_shape) if orig_shape else out[0]


def swiglu_hw_dedicated(x, g) -> np.ndarray:
    """tr_swiglu.sv's OWN standalone precision (BITS=8 ln step) -- bit-exact
    to its RTL (verify_block.py swiglu_baseline, 2048/2048), NOT the shared-crossbar
    precision swiglu_hw() above computes. Use this one to measure
    tr_swiglu.sv's own fp32 accuracy; use swiglu_hw() to measure what the
    new tr_soc_ctrl_int opcode (reusing the shared VPU crossbar) would give.
    x, g: any-length int8 arrays, same shape -> same shape int8."""
    orig_shape = np.asarray(x).shape
    x = np.ascontiguousarray(x, dtype=np.int8).reshape(-1)
    g = np.ascontiguousarray(g, dtype=np.int8).reshape(-1)
    assert x.shape == g.shape
    out = np.empty_like(x)
    _lib.tr_hw_swiglu_dedicated_batch(_i8_ptr(x), _i8_ptr(g), _i8_ptr(out), x.size)
    return out.reshape(orig_shape) if orig_shape else out[0]


def swiglu_hw_bestfit(x, g) -> np.ndarray:
    """Best-fit SwiGLU: change A (flat alpha=1, true SiLU slope) + change C
    (saturating gate-multiply), BOTH NOW REAL RTL (alpha_stabilizer.sv's
    flat_mode port, tr_nonlinear_vpu.sv's vecmul_scale_mode==3'b100 branch),
    bit-exact to that RTL -- confirmed via
    tb_soc/peripheral_modules/alpha_stabilizer/alpha_stabilizer_tb.sv
    (change A) and tb_soc/tr_nonlinear_vpu/tr_nonlinear_vpu_tb.sv TEST 4b
    (change C). Change B (wider BITS=8 ln) was measured and dropped -- see
    docs/llama/overview.md.
    x, g: any-length int8 arrays, same shape -> same shape int8."""
    orig_shape = np.asarray(x).shape
    x = np.ascontiguousarray(x, dtype=np.int8).reshape(-1)
    g = np.ascontiguousarray(g, dtype=np.int8).reshape(-1)
    assert x.shape == g.shape
    out = np.empty_like(x)
    _lib.tr_hw_swiglu_bestfit_batch(_i8_ptr(x), _i8_ptr(g), _i8_ptr(out), x.size)
    return out.reshape(orig_shape) if orig_shape else out[0]


def quant(acc, mult: int, shift: int) -> np.ndarray:
    """Bit-accurate hardware requantizer: round-half-up (acc*mult+bias)>>shift,
    clipped to [-128,127]. acc: any-shape int array -> same shape int8."""
    orig_shape = np.asarray(acc).shape
    acc = np.ascontiguousarray(acc, dtype=np.int64).reshape(-1)
    out = np.empty(acc.size, dtype=np.int8)
    _lib.tr_hw_quant_batch(acc.ctypes.data_as(_i64p), int(mult), int(shift),
                           _i8_ptr(out), acc.size)
    return out.reshape(orig_shape) if orig_shape else out[0]


def rmsnorm_ln_pass(xq: int) -> int:
    """RMSNorm Pass 2 (ln, Q4.4), exposed for diagnostics only -- the
    correctness-critical path is rmsnorm_hw()."""
    return int(_lib.tr_hw_ln4(int(xq)))


def rmsnorm_exp_pass(x: int) -> int:
    """RMSNorm Pass 3 (exp backbone, Q4.4), exposed for diagnostics only --
    the correctness-critical path is rmsnorm_hw()."""
    return int(_lib.tr_hw_exp_backbone(int(np.int8(x))))


def matmul_tile(A: np.ndarray, b: np.ndarray, c: np.ndarray,
                mult: int, shift: int) -> np.ndarray:
    """Bit-accurate single-tile matmul+requant (dot_product_engine +
    requantize_engine_int chained): y[m] = quant(c[m] + sum_k(A[m][k]*b[k])).
    A:(4,8) int8, b:(8,) int8, c:(4,) int32 -> y:(4,) int8."""
    A = np.ascontiguousarray(A, dtype=np.int8).reshape(-1)
    assert A.size == 32
    b = np.ascontiguousarray(b, dtype=np.int8)
    assert b.shape == (8,)
    c = np.ascontiguousarray(c, dtype=np.int32)
    assert c.shape == (4,)
    y = np.empty(4, dtype=np.int8)
    _lib.tr_hw_matmul(_i8_ptr(A), _i8_ptr(b), c.ctypes.data_as(_i32p),
                      int(mult), int(shift), _i8_ptr(y))
    return y
