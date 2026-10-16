"""
models/flash_attn.py — Flash attention reference (single head, CPU-only).

Flash attention avoids materialising the full seq_len x seq_len score matrix.
Instead it maintains three running scalars per query and accumulates the
weighted V sum in a single pass over the keys.

Running state (all in Q24 fixed-point for the exp values):
    m   : INT8   — running max of scores seen so far
    l   : int64  — Q24 sum of exp(score_j - m) for all j seen
    o   : int64[head_dim] — sum of exp(score_j - m) * V_T[:, j]

When a new score s_j > m (new max found):
    rescale l ← l * exp(m - s_j)          # exp(m - s_j) is Q24, divide by 2^24
    rescale o ← o * exp(m - s_j)
    m ← s_j
    e_j = EXP_LUT[0] = 1.0 in Q24

Final normalisation:
    acc[d] = round(o[d] * 127 / l)        # scale to match softmax_row [0,127] range
    out[d] = quant(acc[d], attn_mult, attn_shift)

This matches what the C tr_flash_attn_query will compute exactly.
standard_attn_query is included for cross-checking: results should agree within +-2 LSB.
"""

from dataclasses import dataclass
import numpy as np
import sys, os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from infra.quant import EXP_LUT, quant, matmul_q, softmax_row


@dataclass
class FlashAttnCfg:
    seq_len:     int = 8
    head_dim:    int = 8
    # score: INT32 dot product -> INT8
    score_mult:  int = 1;  score_shift: int = 3
    # attn output: INT32 weighted sum -> INT8
    attn_mult:   int = 1;  attn_shift:  int = 7
    # Causal masking (roadmap.md §8.8): when True, query position s only
    # attends to keys 0..s (autoregressive decoding, e.g. LLaMA), not the
    # full bidirectional seq_len range. False (default) is the original
    # ViT-Tiny behaviour, unchanged.
    causal:      bool = False


def _dot_quant(k_j, q, mult, shift):
    """INT8 score: quant(dot(k_j, q), mult, shift), via the RTL-verified quantizer."""
    acc = int(np.dot(k_j.astype(np.int32), q.astype(np.int32)))
    return int(quant(acc, mult, shift))


def flash_attn_query(Q_vec, K, V_T, cfg, query_pos=None):
    """
    Flash attention for a single query vector.

    Q_vec : (head_dim,)        int8   query
    K     : (seq_len, head_dim) int8   key matrix
    V_T   : (head_dim, seq_len) int8   value matrix, already transposed
    cfg   : FlashAttnCfg
    query_pos : this query's position in the sequence. Required when
        cfg.causal=True (keys j > query_pos are skipped, not just masked to
        0 weight -- a skipped tile needs no compute, matching a real
        autoregressive decode loop where future keys don't exist yet).
        Ignored when cfg.causal=False (the original, bidirectional
        behaviour, unchanged).

    Returns (head_dim,) int8.
    """
    c = cfg
    seq_len  = K.shape[0]
    head_dim = V_T.shape[0]
    if c.causal:
        assert query_pos is not None, "query_pos is required when cfg.causal=True"
        seq_len = min(seq_len, query_pos + 1)

    m = None                                    # running INT8 max score (None = uninitialised)
    l = 0                                       # Q24 exp-sum
    o = np.zeros(head_dim, dtype=np.int64)      # Q24 * INT8 accumulator

    for j in range(seq_len):
        s_j = _dot_quant(K[j], Q_vec, c.score_mult, c.score_shift)

        if m is None:
            m   = s_j
            e_j = EXP_LUT[0]                   # exp(0) = 1.0 in Q24
        elif s_j > m:
            # New maximum: rescale old l and o by exp(m_old - m_new) before updating m.
            # exp(m - s_j) = EXP_LUT[(s_j - m) & 0xFF] (argument is positive delta).
            scale = EXP_LUT[(s_j - m) & 0xFF]
            l     = int((l * scale + (1 << 23)) >> 24)    # rounded Q24 multiply
            o     = (o * scale + (1 << 23)) >> 24
            m     = s_j
            e_j   = EXP_LUT[0]
        else:
            e_j = EXP_LUT[(m - s_j) & 0xFF]

        l += e_j
        o += e_j * V_T[:, j].astype(np.int64)

    if l == 0:
        return np.zeros(head_dim, dtype=np.int8)

    # Normalise: scale o by 127/l so the weighted sum is in the same range as
    # softmax_row output (0..127), then apply attn requantisation.
    acc = (o * 127 + l // 2) // l              # round(o * 127 / l), int64
    return quant(acc, c.attn_mult, c.attn_shift).astype(np.int8)


def flash_attn_head(Q, K, V_T, cfg):
    """
    Flash attention for all query positions.
    Q   : (seq_len, head_dim) int8
    K   : (seq_len, head_dim) int8
    V_T : (head_dim, seq_len) int8
    Returns (seq_len, head_dim) int8.
    """
    return np.stack([flash_attn_query(Q[s], K, V_T, cfg, query_pos=s) for s in range(cfg.seq_len)])


# ── Standard (non-flash) reference for cross-checking ────────────────────────

def standard_attn_query(Q_vec, K, V_T, cfg, query_pos=None):
    """
    Equivalent reference using softmax_row then matmul.
    Materialises the full score row — O(seq_len) memory.
    Results should agree with flash_attn_query within +-2 LSB.
    query_pos: same causal-masking semantics as flash_attn_query.
    """
    c = cfg
    seq_len = K.shape[0]
    if c.causal:
        assert query_pos is not None, "query_pos is required when cfg.causal=True"
        seq_len = min(seq_len, query_pos + 1)
    scores = np.array(
        [_dot_quant(K[j], Q_vec, c.score_mult, c.score_shift) for j in range(seq_len)],
        dtype=np.int8,
    )
    attn = softmax_row(scores)                 # (seq_len,) int8, range [0, 127]
    return matmul_q(V_T[:, :seq_len], attn, c.attn_mult, c.attn_shift)


def standard_attn_head(Q, K, V_T, cfg):
    """Standard attention for all query positions."""
    return np.stack([standard_attn_query(Q[s], K, V_T, cfg, query_pos=s) for s in range(cfg.seq_len)])