"""
models/vit_block.py — INT8 ViT encoder block reference forward pass (Pre-Norm).

Forward pass:
  x_norm[s]  = rmsnorm(x[s])                    pre-attention norm (per N=8 group)
  Q,K,V = matmul_q(W_{Q,K,V}, x_norm[s])        per token s
  scores[s] = matmul_q(K_h, Q_h[s])             per head h  (K_h is the matrix)
  attn[s]   = softmax_row(scores[s])
  out_h[s]  = matmul_q(V_h_T, attn[s])
  proj[s]   = matmul_q(W_O, concat_heads(out_h[s]))
  x[s]     += proj[s]                            residual (original x, not x_norm)
  x_norm[s]  = rmsnorm(x[s])                    pre-FFN norm
  ffn_h[s]  = matmul_gelu_q(W_gate, x_norm[s])
  ffn_out[s]= matmul_q(W_down, ffn_h[s])
  x[s]     += ffn_out[s]                         residual
"""

from dataclasses import dataclass
import numpy as np
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from infra.quant import matmul_q, matmul_gelu_q, saturating_add
from models.flash_attn import FlashAttnCfg, flash_attn_query
from models.rmsnorm import rmsnorm_hw


def _rmsnorm_vec(v: np.ndarray, stats: dict = None, tag: str = None) -> np.ndarray:
    """Apply hardware RMSNorm per N=8 group over a dim-element vector.
    If stats is given, appends each group's Σx² under stats[tag] (list) —
    used to measure how much of the input falls below the HW RMSNorm's
    ~3000 valid-range floor (see models/rmsnorm.py)."""
    groups = []
    for i in range(0, len(v), 8):
        grp = v[i:i+8]
        if stats is not None:
            stats.setdefault(tag, []).append(int(np.sum(grp.astype(np.int32) ** 2)))
        groups.append(rmsnorm_hw(grp))
    return np.concatenate(groups)


@dataclass
class VitBlockCfg:
    seq_len:   int = 4
    dim:       int = 16
    n_heads:   int = 2
    ffn_dim:   int = 32
    # Quantization scale factors: q = (acc * mult) >> shift
    proj_mult:       int = 1;  proj_shift:       int = 7
    score_mult:      int = 1;  score_shift:      int = 9
    attn_mult:       int = 1;  attn_shift:       int = 9
    oproj_mult:      int = 1;  oproj_shift:      int = 7
    ffn_gate_mult:   int = 1;  ffn_gate_shift:   int = 7
    ffn_down_mult:   int = 1;  ffn_down_shift:   int = 8

    @property
    def head_dim(self) -> int:
        return self.dim // self.n_heads


@dataclass
class VitBlockWeights:
    W_Q:    np.ndarray   # (dim, dim)  int8
    W_K:    np.ndarray   # (dim, dim)  int8
    W_V:    np.ndarray   # (dim, dim)  int8
    W_O:    np.ndarray   # (dim, dim)  int8
    W_gate: np.ndarray   # (ffn_dim, dim)  int8
    W_down: np.ndarray   # (dim, ffn_dim)  int8

    @staticmethod
    def random(cfg: VitBlockCfg, seed: int = 42) -> "VitBlockWeights":
        rng = np.random.default_rng(seed)
        def w(shape):
            return np.clip(rng.integers(-8, 9, shape), -128, 127).astype(np.int8)
        return VitBlockWeights(
            W_Q=w((cfg.dim, cfg.dim)),   W_K=w((cfg.dim, cfg.dim)),
            W_V=w((cfg.dim, cfg.dim)),   W_O=w((cfg.dim, cfg.dim)),
            W_gate=w((cfg.ffn_dim, cfg.dim)),
            W_down=w((cfg.dim, cfg.ffn_dim)),
        )


def forward(x_in: np.ndarray, weights: VitBlockWeights, cfg: VitBlockCfg,
           stats: dict = None) -> np.ndarray:
    """
    Run one ViT encoder block.
    x_in: (seq_len, dim) int8
    stats: optional dict; if given, collects RMSNorm Σx² samples under
        stats['pre_attn'] / stats['pre_ffn'] (see _rmsnorm_vec).
    Returns: (seq_len, dim) int8
    """
    c = cfg
    w = weights
    x = x_in.copy()

    # Pre-attention RMSNorm + Q, K, V projections
    X_norm = np.stack([_rmsnorm_vec(x[s], stats, 'pre_attn') for s in range(c.seq_len)])
    Q = np.stack([matmul_q(w.W_Q, X_norm[s], c.proj_mult, c.proj_shift) for s in range(c.seq_len)])
    K = np.stack([matmul_q(w.W_K, X_norm[s], c.proj_mult, c.proj_shift) for s in range(c.seq_len)])
    V = np.stack([matmul_q(w.W_V, X_norm[s], c.proj_mult, c.proj_shift) for s in range(c.seq_len)])

    # Multi-head attention (flash attention — online softmax, no N×N score matrix)
    fa_cfg = FlashAttnCfg(
        seq_len=c.seq_len, head_dim=c.head_dim,
        score_mult=c.score_mult, score_shift=c.score_shift,
        attn_mult=c.attn_mult,   attn_shift=c.attn_shift,
    )
    head_out = np.zeros((c.seq_len, c.dim), dtype=np.int8)
    for h in range(c.n_heads):
        hb, he = h * c.head_dim, (h + 1) * c.head_dim
        K_h   = K[:, hb:he].copy()                 # (seq_len, head_dim)
        V_h_T = V[:, hb:he].T.copy()               # (head_dim, seq_len)
        for s in range(c.seq_len):
            head_out[s, hb:he] = flash_attn_query(Q[s, hb:he], K_h, V_h_T, fa_cfg)

    # Output projection + residual
    for s in range(c.seq_len):
        proj = matmul_q(w.W_O, head_out[s], c.oproj_mult, c.oproj_shift)
        x[s] = saturating_add(x[s], proj)

    # Pre-FFN RMSNorm + FFN + residual
    for s in range(c.seq_len):
        x_norm_s = _rmsnorm_vec(x[s], stats, 'pre_ffn')
        ffn_h    = matmul_gelu_q(w.W_gate, x_norm_s, c.ffn_gate_mult, c.ffn_gate_shift)
        ffn_out  = matmul_q(w.W_down, ffn_h,          c.ffn_down_mult, c.ffn_down_shift)
        x[s]     = saturating_add(x[s], ffn_out)

    return x


def forward_stack(x_in: np.ndarray,
                  weights_list: list,
                  cfg: VitBlockCfg,
                  rmsnorm_ssq_warn: bool = True) -> np.ndarray:
    """
    Chain multiple ViT encoder blocks: output of block n feeds block n+1.

    weights_list : list of VitBlockWeights, one per layer.
    rmsnorm_ssq_warn : if True, print a warning when Σx² < 3000 for any
                       N=8 group going into RMSNorm (hardware valid-range
                       constraint, roadmap §5a).
    Returns: (seq_len, dim) int8.
    """
    x = x_in.copy()
    for layer_idx, w in enumerate(weights_list):
        # Check RMSNorm valid-range constraint before each block's pre-attn norm.
        if rmsnorm_ssq_warn:
            for s in range(cfg.seq_len):
                for g in range(cfg.dim // 8):
                    grp = x[s, g*8:(g+1)*8].astype(np.int32)
                    ssq = int(np.sum(grp ** 2))
                    if ssq < 3000:
                        print(f"  WARNING layer {layer_idx} tok {s} group {g}: "
                              f"Σx²={ssq} < 3000 (RMSNorm hw constraint)")
        x = forward(x, w, cfg)
    return x