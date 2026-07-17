"""
infra/tr_math_hw.py — Python entry point to the single, unified, RTL-verified
hardware math model (src/ips/tr_ptq/emulation/tr_math_model.hpp).

Why this exists: cpu_math_model.cpp is the golden model verify_block.py checks
against real RTL (xrun). Before this module, Python-side references (rmsnorm.py,
infra/quant.py) were SEPARATE hand-ported reimplementations of the same
hardware — and one of them (gelu_int8) had silently drifted from the real
hardware (wrong shape AND wrong fixed-point scale; see docs/known_issues.md).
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


def _ensure_built():
    if (os.path.exists(_SO_PATH)
            and os.path.getmtime(_SO_PATH) > os.path.getmtime(_SRC_PATH)
            and os.path.getmtime(_SO_PATH) > os.path.getmtime(_HDR_PATH)):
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

_lib.tr_hw_gelu.argtypes = [_i8p, _i8p]
_lib.tr_hw_gelu.restype = None
_lib.tr_hw_gelu_batch.argtypes = [_i8p, _i8p, ctypes.c_int32]
_lib.tr_hw_gelu_batch.restype = None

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


def gelu_hw(x) -> np.ndarray:
    """Bit-accurate hardware VPU GELU. x: any-length int8 array -> same shape int8.
    Purely element-wise (no cross-lane coupling)."""
    orig_shape = np.asarray(x).shape
    x = np.ascontiguousarray(x, dtype=np.int8).reshape(-1)
    out = np.empty_like(x)
    _lib.tr_hw_gelu_batch(_i8_ptr(x), _i8_ptr(out), x.size)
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
