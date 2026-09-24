"""
models/vit_tiny.py — ViT-Tiny forward pass for PULPenix INT8 inference.

Two computation paths:

  forward_float(img_uint8, weights, cfg)
      Hardware-equivalent float pass: per-N=8 RMSNorm, no biases, split Q/K/V.
      Used to verify that the calibrated INT8 model tracks the float model, and
      to generate the 'golden' reference for calibration data collection.

  forward_int8(img_uint8, weights_int8, scales_list, cfg)
      Full INT8 path: patch embed → CLS/pos embed → N×tr_vit_block equivalent
      using matmul_q + flash_attn_query + matmul_gelu_q.
      This matches what tr_vit_block() runs in firmware.

Weight loading:
  VitTinyWeights.load_from_timm(timm_model, cfg)
      Splits the fused QKV weight, reshapes patch conv weight, and returns a
      VitTinyWeights holding float32 numpy arrays.

Architecture note:
  The pretrained timm model uses LayerNorm; our hardware uses per-group RMSNorm
  (N=8 groups). This causes some accuracy degradation relative to the FP32
  timm baseline — acceptable at Phase 5/6 and noted as a Phase 7 trade-off.
"""

from dataclasses import dataclass, field
from typing import List, Optional
import numpy as np
import sys, os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from infra.quant import matmul_q, matmul_gelu_q, saturating_add, EXP_LUT
from models.flash_attn import FlashAttnCfg, flash_attn_query
from models.rmsnorm import rmsnorm_hw


# ── Config ────────────────────────────────────────────────────────────────────

@dataclass
class VitTinyCfg:
    img_size:    int = 224
    patch_size:  int = 16
    n_patches:   int = 196    # (224//16)^2
    seq_len:     int = 197    # n_patches + 1 (CLS)
    dim:         int = 192
    n_heads:     int = 3
    head_dim:    int = 64     # dim // n_heads
    ffn_dim:     int = 768    # 4 * dim
    n_layers:    int = 12
    n_classes:   int = 1000


VIT_TINY_CFG = VitTinyCfg()

# ImageNet preprocessing constants (matches timm defaults)
_IMAGENET_MEAN = np.array([0.5, 0.5, 0.5], np.float32)
_IMAGENET_STD  = np.array([0.5, 0.5, 0.5], np.float32)


# ── Weight container ──────────────────────────────────────────────────────────

@dataclass
class VitTinyWeights:
    """Holds numpy arrays for all ViT-Tiny weights.  Can be float32 or int8."""
    W_Q:    List[np.ndarray]   # n_layers × (dim, dim)
    W_K:    List[np.ndarray]
    W_V:    List[np.ndarray]
    W_O:    List[np.ndarray]   # output projection  (dim, dim)
    W_gate: List[np.ndarray]   # FFN fc1             (ffn_dim, dim)
    W_down: List[np.ndarray]   # FFN fc2             (dim, ffn_dim)
    W_patch:   np.ndarray      # (dim, patch_size^2 * 3)
    pos_embed: np.ndarray      # (seq_len, dim)
    cls_token: np.ndarray      # (dim,)
    W_head:    np.ndarray      # (n_classes, dim)
    norm_weight: np.ndarray = None   # (dim,) final LayerNorm affine scale
    norm_bias:   np.ndarray = None   # (dim,) final LayerNorm affine shift

    # Per-block LayerNorm affine params (real LayerNorm, not the RMSNorm
    # approximation -- see docs/known_issues.md). n_layers × (dim,) each.
    norm1_weight: List[np.ndarray] = None   # pre-attention norm
    norm1_bias:   List[np.ndarray] = None
    norm2_weight: List[np.ndarray] = None   # pre-FFN norm
    norm2_bias:   List[np.ndarray] = None

    # Linear-layer biases, previously omitted entirely (see docs/known_issues.md).
    b_Q:    List[np.ndarray] = None   # n_layers × (dim,)
    b_K:    List[np.ndarray] = None
    b_V:    List[np.ndarray] = None
    b_O:    List[np.ndarray] = None
    b_gate: List[np.ndarray] = None   # n_layers × (ffn_dim,)
    b_down: List[np.ndarray] = None   # n_layers × (dim,)
    b_patch: np.ndarray = None        # (dim,)
    b_head:  np.ndarray = None        # (n_classes,)

    @staticmethod
    def load_from_timm(model, cfg: VitTinyCfg = VIT_TINY_CFG) -> "VitTinyWeights":
        """Extract weights from a timm vit_tiny_patch16_224 model."""
        def t(x):
            return x.detach().float().numpy()

        W_Q, W_K, W_V, W_O, W_gate, W_down = [], [], [], [], [], []
        b_Q, b_K, b_V, b_O, b_gate, b_down = [], [], [], [], [], []
        norm1_weight, norm1_bias, norm2_weight, norm2_bias = [], [], [], []
        for i in range(cfg.n_layers):
            b = model.blocks[i]
            qkv   = t(b.attn.qkv.weight)          # (3*dim, dim)
            qkv_b = t(b.attn.qkv.bias)             # (3*dim,)
            W_Q.append(qkv[:cfg.dim].copy());          b_Q.append(qkv_b[:cfg.dim].copy())
            W_K.append(qkv[cfg.dim:2*cfg.dim].copy()); b_K.append(qkv_b[cfg.dim:2*cfg.dim].copy())
            W_V.append(qkv[2*cfg.dim:].copy());        b_V.append(qkv_b[2*cfg.dim:].copy())
            W_O.append(t(b.attn.proj.weight));    b_O.append(t(b.attn.proj.bias))
            W_gate.append(t(b.mlp.fc1.weight));   b_gate.append(t(b.mlp.fc1.bias))
            W_down.append(t(b.mlp.fc2.weight));   b_down.append(t(b.mlp.fc2.bias))
            norm1_weight.append(t(b.norm1.weight)); norm1_bias.append(t(b.norm1.bias))
            norm2_weight.append(t(b.norm2.weight)); norm2_bias.append(t(b.norm2.bias))

        # Patch embed conv: (dim, 3, patch, patch) → (dim, 768)
        W_patch = t(model.patch_embed.proj.weight).reshape(cfg.dim, -1)
        b_patch = t(model.patch_embed.proj.bias)     # (dim,)
        pos_embed = t(model.pos_embed).squeeze(0)   # (seq_len, dim)
        cls_token = t(model.cls_token).squeeze()     # (dim,)
        W_head    = t(model.head.weight)             # (n_classes, dim)
        b_head    = t(model.head.bias)                # (n_classes,)
        norm_weight = t(model.norm.weight)            # (dim,) final LayerNorm
        norm_bias   = t(model.norm.bias)              # (dim,)

        return VitTinyWeights(
            W_Q=W_Q, W_K=W_K, W_V=W_V, W_O=W_O,
            W_gate=W_gate, W_down=W_down,
            W_patch=W_patch, pos_embed=pos_embed,
            cls_token=cls_token, W_head=W_head,
            norm_weight=norm_weight, norm_bias=norm_bias,
            norm1_weight=norm1_weight, norm1_bias=norm1_bias,
            norm2_weight=norm2_weight, norm2_bias=norm2_bias,
            b_Q=b_Q, b_K=b_K, b_V=b_V, b_O=b_O,
            b_gate=b_gate, b_down=b_down,
            b_patch=b_patch, b_head=b_head,
        )

    def quantize(self, patch_scale: Optional[float] = None) -> "VitTinyWeights":
        """Per-tensor max-abs INT8 quantization of all weight matrices.

        patch_scale: the calibrated scale forward_int8()'s patch-embed
            matmul output (x_p) requantizes to (OP_SCALES['patch_embed'],
            from calibrate_vit_tiny.py). If given, pos_embed and cls_token
            are quantized to THIS scale instead of their own independent
            max(|w|)/127 -- required for correctness, since forward_int8()
            (and the firmware's tr_add()) add x_p_int8 + pos_embed_int8 as
            a RAW int8 add, with no dequant/requant step around it the way
            every other bias-add in the model has. Two int8 codes are only
            addable as raw integers when they share a scale; on this
            checkpoint pos_embed/cls_token's own scale was ~1.6x
            patch_scale, so every CLS/pos-embed add combined
            physically-mismatched quantities. Confirmed against a real FPGA
            0/15 accuracy result.

            Usually None here: patch_scale isn't known until AFTER
            calibration runs (which happens after export, and doesn't
            depend on pos_embed's own quantization) -- calibrate_vit_tiny.py
            corrects pos_embed/cls_token in a second pass via
            fix_pos_embed_cls_scale() once OP_SCALES['patch_embed'] exists.
            Passing it here is only for a caller that already has it.
        """
        def q(w: np.ndarray) -> np.ndarray:
            m = float(np.max(np.abs(w)))
            if m == 0:
                return np.zeros_like(w, dtype=np.int8)
            return np.clip(np.round(w * 127.0 / m), -127, 127).astype(np.int8)

        def q_scale(w: np.ndarray, scale: float) -> np.ndarray:
            return np.clip(np.round(w / scale), -127, 127).astype(np.int8)

        return VitTinyWeights(
            W_Q=[q(w) for w in self.W_Q],
            W_K=[q(w) for w in self.W_K],
            W_V=[q(w) for w in self.W_V],
            W_O=[q(w) for w in self.W_O],
            W_gate=[q(w) for w in self.W_gate],
            W_down=[q(w) for w in self.W_down],
            W_patch=q(self.W_patch),
            pos_embed=(q(self.pos_embed) if patch_scale is None
                      else q_scale(self.pos_embed, patch_scale)),
            cls_token=(q(self.cls_token) if patch_scale is None
                      else q_scale(self.cls_token, patch_scale)),
            W_head=q(self.W_head),
            # LayerNorm affine params and all biases are applied in float
            # precision (dequant -> op -> requant around the matmul HW,
            # i.e. computed in software on the RISC-V core) -- not
            # quantized, just carried through unchanged. See forward_int8.
            norm_weight=self.norm_weight,     norm_bias=self.norm_bias,
            norm1_weight=self.norm1_weight,   norm1_bias=self.norm1_bias,
            norm2_weight=self.norm2_weight,   norm2_bias=self.norm2_bias,
            b_Q=self.b_Q, b_K=self.b_K, b_V=self.b_V, b_O=self.b_O,
            b_gate=self.b_gate, b_down=self.b_down,
            b_patch=self.b_patch, b_head=self.b_head,
        )

    def weight_scale(self, attr: str, idx: Optional[int] = None) -> float:
        """Return the float → INT8 scale factor for one weight matrix."""
        w = getattr(self, attr)
        if idx is not None:
            w = w[idx]
        return float(np.max(np.abs(w))) / 127.0


# ── Preprocessing + patch extraction ─────────────────────────────────────────

def preprocess(img_uint8: np.ndarray) -> np.ndarray:
    """uint8 (H, W, 3) → float32 (H, W, 3), ImageNet-normalised."""
    return (img_uint8.astype(np.float32) / 255.0 - _IMAGENET_MEAN) / _IMAGENET_STD


def patch_input_scale(n_samples: int = 64, seed: int = 0) -> float:
    """
    Patch-embedding input activation scale: percentile-99.9 of |preprocessed
    pixels| over fixed-seed random images, divided by 127.  This is the same
    quantity calibrate_vit_tiny.py derives for the 'patch_embed' hook (its
    scale_x), so an INT8 patch quantised with this scale is consistent with the
    calibrated (patch_mult, patch_shift).  Deterministic — call once and reuse.
    """
    rng = np.random.default_rng(seed)
    flat = [preprocess(rng.integers(0, 256, (224, 224, 3), np.uint8)).ravel()
            for _ in range(n_samples)]
    return float(np.percentile(np.abs(np.concatenate(flat)), 99.9)) / 127.0


def extract_patches(img_norm: np.ndarray, cfg: VitTinyCfg = VIT_TINY_CFG) -> np.ndarray:
    """
    Rasterise (H, W, 3) float image into (n_patches, patch_size^2*3) patches.
    Row-major (left-to-right, top-to-bottom) — matches timm's patch ordering.

    Each patch is flattened in (C, kH, kW) order (channel slowest, then row,
    then column) to match how W_patch is derived from the conv kernel's
    native (C_out, C_in, kH, kW) layout via `.reshape(192, -1)` — NOT (H, W, C)
    pixel order, which would silently transpose channel against spatial axes.
    """
    H, W, C = img_norm.shape
    P = cfg.patch_size
    n_h, n_w = H // P, W // P
    patches = []
    for ph in range(n_h):
        for pw in range(n_w):
            patch = img_norm[ph*P:(ph+1)*P, pw*P:(pw+1)*P, :]
            patches.append(patch.transpose(2, 0, 1).ravel())
    return np.stack(patches, axis=0)   # (n_patches, C*P*P)


# ── Hardware-equivalent float helpers ────────────────────────────────────────

def _rmsnorm_float_group(x: np.ndarray) -> np.ndarray:
    """Float RMSNorm over N=8 elements (matches rmsnorm_hw() in the limit)."""
    rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2) + 1e-6))
    return (x / rms).astype(np.float32)


def _rmsnorm_vec(x: np.ndarray) -> np.ndarray:
    """Apply float RMSNorm per N=8 group over a dim-element vector."""
    return np.concatenate([_rmsnorm_float_group(x[i:i+8]) for i in range(0, len(x), 8)])


def _float_softmax(x: np.ndarray, axis: int = -1) -> np.ndarray:
    e = np.exp(x - x.max(axis=axis, keepdims=True))
    return e / e.sum(axis=axis, keepdims=True)


def _float_gelu(x: np.ndarray) -> np.ndarray:
    import math
    return x * 0.5 * (1.0 + np.vectorize(math.erf)(x / math.sqrt(2.0)))


# ── Float forward pass (HW-equivalent) ───────────────────────────────────────

def _layernorm_vec(x: np.ndarray, weight: np.ndarray, bias: np.ndarray,
                   eps: float = 1e-6) -> np.ndarray:
    """Real LayerNorm over a dim-element vector: mean-subtract, variance-
    normalize, learned per-channel affine. This is what the pretrained
    checkpoint actually uses at every norm point (norm1/norm2/norm) -- NOT
    the RMSNorm-per-8-group approximation, which was found to collapse
    accuracy to 0% (see docs/known_issues.md). Computed in software (host/
    RISC-V), not the XBOX HW sequencer -- see forward_int8."""
    m = x.mean()
    v = x.var()
    return (x - m) / np.sqrt(v + eps) * weight + bias


def _float_block(x: np.ndarray, weights: VitTinyWeights,
                 layer: int, cfg: VitTinyCfg) -> np.ndarray:
    """
    One encoder block — pure float, real per-block LayerNorm + biases,
    matching the actual pretrained checkpoint's architecture.
    x: (seq_len, dim) float32  — modified in place (residual); also returned.
    """
    i = layer
    # Pre-attention LayerNorm
    X_norm = np.stack([_layernorm_vec(x[s], weights.norm1_weight[i], weights.norm1_bias[i])
                       for s in range(cfg.seq_len)])

    # QKV projections
    Q = X_norm @ weights.W_Q[i].T + weights.b_Q[i]    # (seq, dim)
    K = X_norm @ weights.W_K[i].T + weights.b_K[i]
    V = X_norm @ weights.W_V[i].T + weights.b_V[i]

    # Multi-head attention (exact float softmax)
    head_out = np.zeros_like(x)
    for h in range(cfg.n_heads):
        hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
        Q_h = Q[:, hb:he]               # (seq, head_dim)
        K_h = K[:, hb:he]
        V_h = V[:, hb:he]
        scale = 1.0 / np.sqrt(cfg.head_dim)
        scores = Q_h @ K_h.T * scale    # (seq, seq)
        attn   = _float_softmax(scores, axis=-1)
        head_out[:, hb:he] = attn @ V_h

    # Output projection + residual
    proj = head_out @ weights.W_O[i].T + weights.b_O[i]
    x = x + proj

    # Pre-FFN LayerNorm
    X_norm2 = np.stack([_layernorm_vec(x[s], weights.norm2_weight[i], weights.norm2_bias[i])
                        for s in range(cfg.seq_len)])

    # FFN: GELU gate then down projection + residual
    ffn_h   = _float_gelu(X_norm2 @ weights.W_gate[i].T + weights.b_gate[i])
    ffn_out = ffn_h @ weights.W_down[i].T + weights.b_down[i]
    x = x + ffn_out
    return x


def forward_float(img_uint8: np.ndarray,
                  weights: VitTinyWeights,
                  cfg: VitTinyCfg = VIT_TINY_CFG) -> np.ndarray:
    """
    Hardware-equivalent float ViT-Tiny forward pass.
    img_uint8 : (224, 224, 3) uint8
    Returns   : (n_classes,) float32 logits
    """
    img = preprocess(img_uint8)
    patches = extract_patches(img, cfg)          # (196, 768)
    x_p = patches @ weights.W_patch.T + weights.b_patch   # (196, 192)

    # Prepend CLS token + add positional embeddings
    x = np.vstack([weights.cls_token[None], x_p]) + weights.pos_embed  # (197, 192)

    # 12 encoder blocks
    for i in range(cfg.n_layers):
        x = _float_block(x, weights, i, cfg)

    # Final LayerNorm (standard ViT applies one before the head; the
    # pretrained head's weights were trained expecting normalized input --
    # omitting this was measured to collapse accuracy to 0/15 on real
    # labeled images, see docs/known_issues.md). Real LayerNorm, not the
    # RMSNorm approximation used at the per-block norm points: RMSNorm has
    # no mean-subtraction or learned affine scale/bias, and empirically
    # that's NOT a good enough approximation.
    cls_norm = _layernorm_vec(x[0], weights.norm_weight, weights.norm_bias)
    logits = cls_norm @ weights.W_head.T + weights.b_head
    return logits


# ── INT8 forward pass (matches firmware tr_vit_block) ────────────────────────

@dataclass
class VitTinyScales:
    """Per-layer INT8 requantizer scales. Lists have n_layers elements."""
    patch_mult:  int = 1;  patch_shift:  int = 14   # patch embedding
    proj_mult:   List[int] = field(default_factory=lambda: [1]*12)
    proj_shift:  List[int] = field(default_factory=lambda: [14]*12)
    score_mult:  List[int] = field(default_factory=lambda: [1]*12)
    score_shift: List[int] = field(default_factory=lambda: [13]*12)
    attn_mult:   List[int] = field(default_factory=lambda: [1]*12)
    attn_shift:  List[int] = field(default_factory=lambda: [7]*12)
    oproj_mult:  List[int] = field(default_factory=lambda: [1]*12)
    oproj_shift: List[int] = field(default_factory=lambda: [14]*12)
    ffn_gate_mult:  List[int] = field(default_factory=lambda: [1]*12)
    ffn_gate_shift: List[int] = field(default_factory=lambda: [14]*12)
    ffn_down_mult:  List[int] = field(default_factory=lambda: [1]*12)
    ffn_down_shift: List[int] = field(default_factory=lambda: [14]*12)

    # Float scale_y per op -- for software bias-add (dequant -> add -> requant
    # around the matmul HW). See calibrate_vit_tiny.py's op_scales.
    patch_scale: float = 1.0
    proj_scale:  List[float] = field(default_factory=lambda: [1.0]*12)
    oproj_scale: List[float] = field(default_factory=lambda: [1.0]*12)
    fc1_scale:   List[float] = field(default_factory=lambda: [1.0]*12)
    fc2_scale:   List[float] = field(default_factory=lambda: [1.0]*12)

    # Float scale for each software-LayerNorm's requantized int8 output. See
    # calibrate_vit_tiny.py's ln_scales.
    ln1_scale: List[float] = field(default_factory=lambda: [1.0]*12)
    ln2_scale: List[float] = field(default_factory=lambda: [1.0]*12)
    final_norm_scale: float = 1.0


def _layernorm_int8(x_int8_row: np.ndarray, weight: np.ndarray, bias: np.ndarray,
                    out_scale: float, eps: float = 1e-6) -> np.ndarray:
    """
    Software LayerNorm on one token's int8 residual-stream vector.

    Mean-subtraction and variance-normalization are exactly invariant to the
    residual stream's (unknown, un-tracked) absolute int8 scale -- if x' = c*x
    for any c>0, (x'-mean(x'))/std(x') == (x-mean(x))/std(x) -- so this can
    operate directly on the raw int8 values without needing that scale. Only
    the affine step (learned float weight/bias) and the final requantization
    need an explicit scale (out_scale, from calibrate_vit_tiny.py's ln_scales,
    chosen to match what the downstream matmul's calibration assumed).

    This mirrors what should run on the RISC-V core (not the XBOX HW
    sequencer): the HW only has an RMSNorm-per-8-group primitive, which was
    measured to collapse accuracy to 0% for this checkpoint's actual weights
    -- see docs/known_issues.md.
    """
    x = x_int8_row.astype(np.float64)
    m = x.mean()
    v = x.var()
    y = (x - m) / np.sqrt(v + eps) * weight + bias
    return np.clip(np.round(y / out_scale), -128, 127).astype(np.int8)


def _add_bias_int8(y_int8: np.ndarray, bias_float: np.ndarray, scale: float) -> np.ndarray:
    """Add a float bias to an int8 tensor via dequant(scale) -> add -> requant(scale),
    computed in software (RISC-V core), matching how _layernorm_int8 requantizes."""
    y = y_int8.astype(np.float64) * scale + bias_float
    return np.clip(np.round(y / scale), -128, 127).astype(np.int8)


def _vit_block_int8(x: np.ndarray, weights: "VitTinyWeights", scales: "VitTinyScales",
                    cfg: "VitTinyCfg", i: int, layer_stats: Optional[dict] = None) -> np.ndarray:
    """One ViT-Tiny encoder block (layer index `i`), matching tr_vit_block_ddr()
    firmware behaviour. x: (seq_len, dim) int8, all tokens. Extracted out of
    forward_int8()'s loop body so debug tooling (deep_debug_reference.py) can
    run a real block (e.g. block 1) on its own, reusing the exact same,
    validated math instead of re-deriving it -- see that script's block-1
    boundary check.
    layer_stats: optional dict (forward_int8's stats[i]); if given, this
    still records 'pre_ffn' Σx² samples at the same point in the block
    forward_int8's un-extracted version used to (post-attention-residual,
    pre-FFN-LayerNorm) -- extracting this loop body changed WHERE that
    collection call site lives, not WHEN it fires relative to the math.
    """
    from infra.quant import quant as _quant, matmul_q, saturating_add
    from infra.tr_math_hw import gelu_hw
    from models.flash_attn import FlashAttnCfg, flash_attn_query

    # Pre-attention LayerNorm (software) + Q, K, V projections (HW matmul)
    X_norm = np.stack([_layernorm_int8(x[s], weights.norm1_weight[i], weights.norm1_bias[i],
                                       scales.ln1_scale[i])
                       for s in range(cfg.seq_len)])
    Q = np.stack([matmul_q(weights.W_Q[i], X_norm[s], scales.proj_mult[i], scales.proj_shift[i])
                 for s in range(cfg.seq_len)])
    K = np.stack([matmul_q(weights.W_K[i], X_norm[s], scales.proj_mult[i], scales.proj_shift[i])
                 for s in range(cfg.seq_len)])
    V = np.stack([matmul_q(weights.W_V[i], X_norm[s], scales.proj_mult[i], scales.proj_shift[i])
                 for s in range(cfg.seq_len)])
    Q = _add_bias_int8(Q, weights.b_Q[i], scales.proj_scale[i])
    K = _add_bias_int8(K, weights.b_K[i], scales.proj_scale[i])
    V = _add_bias_int8(V, weights.b_V[i], scales.proj_scale[i])

    # Multi-head flash attention (HW-equivalent)
    fa_cfg = FlashAttnCfg(seq_len=cfg.seq_len, head_dim=cfg.head_dim,
                          score_mult=scales.score_mult[i], score_shift=scales.score_shift[i],
                          attn_mult=scales.attn_mult[i],   attn_shift=scales.attn_shift[i])
    head_out = np.zeros_like(x)
    for h in range(cfg.n_heads):
        hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
        K_h   = K[:, hb:he].copy()
        V_h_T = V[:, hb:he].T.copy()
        for s in range(cfg.seq_len):
            head_out[s, hb:he] = flash_attn_query(Q[s, hb:he], K_h, V_h_T, fa_cfg)

    # Output projection (HW matmul) + bias + residual
    proj = np.stack([matmul_q(weights.W_O[i], head_out[s], scales.oproj_mult[i], scales.oproj_shift[i])
                    for s in range(cfg.seq_len)])
    proj = _add_bias_int8(proj, weights.b_O[i], scales.oproj_scale[i])
    x = saturating_add(x, proj)

    if layer_stats is not None:
        for s in range(cfg.seq_len):
            for g in range(cfg.dim // 8):
                grp = x[s, g*8:(g+1)*8].astype(np.int32)
                layer_stats.setdefault('pre_ffn', []).append(int(np.sum(grp ** 2)))

    # Pre-FFN LayerNorm (software) + FFN gate (HW matmul + bias) + GELU (HW) + down (HW matmul + bias) + residual
    X_norm2 = np.stack([_layernorm_int8(x[s], weights.norm2_weight[i], weights.norm2_bias[i],
                                        scales.ln2_scale[i])
                        for s in range(cfg.seq_len)])
    pre_gelu = np.stack([_quant(np.asarray(weights.W_gate[i], np.int32) @ np.asarray(X_norm2[s], np.int32),
                                scales.ffn_gate_mult[i], scales.ffn_gate_shift[i])
                         for s in range(cfg.seq_len)])
    pre_gelu = _add_bias_int8(pre_gelu, weights.b_gate[i], scales.fc1_scale[i])
    ffn_h = gelu_hw(pre_gelu)
    ffn_out = np.stack([matmul_q(weights.W_down[i], ffn_h[s], scales.ffn_down_mult[i], scales.ffn_down_shift[i])
                       for s in range(cfg.seq_len)])
    ffn_out = _add_bias_int8(ffn_out, weights.b_down[i], scales.fc2_scale[i])
    return saturating_add(x, ffn_out)


def forward_int8(img_uint8: np.ndarray,
                 weights: VitTinyWeights,
                 scales: VitTinyScales,
                 cfg: VitTinyCfg = VIT_TINY_CFG,
                 patch_scale_x: Optional[float] = None,
                 stats: Optional[dict] = None,
                 stop_after_block: Optional[int] = None) -> np.ndarray:
    """
    INT8 ViT-Tiny forward pass matching tr_vit_block_ddr() firmware behaviour
    (the firmware's on-device patch-embed and encoder blocks — see
    docs/architecture/hardware_matmul.md).
    img_uint8 : (224, 224, 3) uint8
    patch_scale_x : patch-input activation scale; computed once via
        patch_input_scale() and cached by the caller if omitted (expensive to
        recompute per image in a calibration loop).
    stats : optional dict; if given, collects per-layer RMSNorm Σx² samples
        (keys 'pre_attn'/'pre_ffn') for collapse-fraction analysis.
    stop_after_block : if given, return the (seq_len, dim) int8 activation
        array right after that 0-indexed block finishes, instead of running
        the rest of the blocks + head. For debug tooling that needs a real,
        validated multi-token block output (e.g. comparing block 1's output
        against a firmware TR_DEEP_DEBUG dump) without re-deriving the block
        math by hand -- see deep_debug_reference.py.
    Returns   : (n_classes,) float32 logits (head runs in float), unless
        stop_after_block is set, in which case (seq_len, dim) int8.
    """
    from infra.quant import quant as _quant, matmul_q, saturating_add
    from infra.tr_math_hw import gelu_hw
    from models.flash_attn import FlashAttnCfg, flash_attn_query

    if patch_scale_x is None:
        patch_scale_x = patch_input_scale()

    img = preprocess(img_uint8)
    patches = extract_patches(img, cfg)   # (196, 768) float

    # Patch embedding: quantise patches to INT8 (same scale gen_image.py uses
    # for the firmware's DDR image stream), then INT8xINT8 matmul + requant —
    # matching the on-device tr_matmul_ddr(DDR_ADDR_W_PATCH, ...) call.
    patch_i8 = np.clip(np.round(patches / patch_scale_x), -127, 127).astype(np.int8)
    acc = patch_i8.astype(np.int32) @ weights.W_patch.T.astype(np.int32)
    x_p = _quant(acc, scales.patch_mult, scales.patch_shift)   # (196, 192) int8
    x_p = _add_bias_int8(x_p, weights.b_patch, scales.patch_scale)

    # CLS token + positional embeddings (in INT8, saturating add)
    #
    # Bug fixed here: `x_p + pos_int8` on two int8 arrays is plain numpy
    # int8 arithmetic, which silently WRAPS on overflow (e.g. -100 + -100
    # -> 56, not -128) rather than saturating -- the np.clip() that used to
    # follow it was a no-op, since the value had already wrapped before the
    # clip ever saw it. tr_add() on the RISC-V core accumulates in int32
    # before clamping, so it saturates correctly; saturating_add() mirrors
    # that and is what every other residual-add in this function already
    # uses. Confirmed against a real FPGA TR_DEEP_DEBUG dump: this line
    # produced x_in[token=1][channel=50] = 126 pre-fix vs. the firmware's
    # (correct) -128.
    cls_int8 = weights.cls_token.astype(np.int8)
    pos_int8 = weights.pos_embed.astype(np.int8)
    x = saturating_add(np.vstack([cls_int8[None], x_p]), pos_int8)

    # 12 encoder blocks. Per-block norms are computed in SOFTWARE (real
    # LayerNorm, not the HW RMSNorm primitive) -- see _layernorm_int8 and
    # docs/known_issues.md. Everything else (matmuls, attention, GELU) still
    # runs through the RTL-verified HW models (matmul_q, flash_attn_query,
    # gelu_hw, quant).
    for i in range(cfg.n_layers):
        layer_stats = None
        if stats is not None:
            layer_stats = {}
            for s in range(cfg.seq_len):
                for g in range(cfg.dim // 8):
                    grp = x[s, g*8:(g+1)*8].astype(np.int32)
                    layer_stats.setdefault('pre_attn', []).append(int(np.sum(grp ** 2)))
            stats[i] = layer_stats

        x = _vit_block_int8(x, weights, scales, cfg, i, layer_stats=layer_stats)

        if stop_after_block is not None and i == stop_after_block:
            return x

    # Final LayerNorm (software) then classification head (float).
    x_cls_norm_i8 = _layernorm_int8(x[0], weights.norm_weight, weights.norm_bias, scales.final_norm_scale)
    x_cls_float = x_cls_norm_i8.astype(np.float32) * scales.final_norm_scale

    # The head matmul runs in float. If weights.W_head is INT8 (the caller
    # passed a fully-quantized VitTinyWeights, e.g. for DDR-loading symmetry
    # with the other weight matrices), dequantize it first -- using it
    # directly as if it were already float silently inflates every logit by
    # ~(127/weight_scale), which used to swamp the real signal even after
    # every other fix (docs/known_issues.md).
    W_head = weights.W_head
    if np.asarray(W_head).dtype == np.int8:
        import importlib.util
        _ws_path = os.path.join(os.path.dirname(__file__), "..", "data", "vit_tiny", "weight_scales.py")
        _spec = importlib.util.spec_from_file_location("_vit_tiny_weight_scales", _ws_path)
        _mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        W_head = W_head.astype(np.float32) * _mod.WEIGHT_SCALES['head_W']

    logits = x_cls_float @ W_head.T + weights.b_head
    return logits
