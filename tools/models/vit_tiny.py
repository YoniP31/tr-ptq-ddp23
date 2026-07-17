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
_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
_IMAGENET_STD  = np.array([0.229, 0.224, 0.225], np.float32)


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

    @staticmethod
    def load_from_timm(model, cfg: VitTinyCfg = VIT_TINY_CFG) -> "VitTinyWeights":
        """Extract weights from a timm vit_tiny_patch16_224 model."""
        def t(x):
            return x.detach().float().numpy()

        W_Q, W_K, W_V, W_O, W_gate, W_down = [], [], [], [], [], []
        for i in range(cfg.n_layers):
            b = model.blocks[i]
            qkv = t(b.attn.qkv.weight)          # (3*dim, dim)
            W_Q.append(qkv[:cfg.dim].copy())
            W_K.append(qkv[cfg.dim:2*cfg.dim].copy())
            W_V.append(qkv[2*cfg.dim:].copy())
            W_O.append(t(b.attn.proj.weight))    # (dim, dim)
            W_gate.append(t(b.mlp.fc1.weight))   # (ffn_dim, dim)
            W_down.append(t(b.mlp.fc2.weight))   # (dim, ffn_dim)

        # Patch embed conv: (dim, 3, patch, patch) → (dim, 768)
        W_patch = t(model.patch_embed.proj.weight).reshape(cfg.dim, -1)
        pos_embed = t(model.pos_embed).squeeze(0)   # (seq_len, dim)
        cls_token = t(model.cls_token).squeeze()     # (dim,)
        W_head    = t(model.head.weight)             # (n_classes, dim)

        return VitTinyWeights(
            W_Q=W_Q, W_K=W_K, W_V=W_V, W_O=W_O,
            W_gate=W_gate, W_down=W_down,
            W_patch=W_patch, pos_embed=pos_embed,
            cls_token=cls_token, W_head=W_head,
        )

    def quantize(self) -> "VitTinyWeights":
        """Per-tensor max-abs INT8 quantization of all weight matrices."""
        def q(w: np.ndarray) -> np.ndarray:
            m = float(np.max(np.abs(w)))
            if m == 0:
                return np.zeros_like(w, dtype=np.int8)
            return np.clip(np.round(w * 127.0 / m), -127, 127).astype(np.int8)

        return VitTinyWeights(
            W_Q=[q(w) for w in self.W_Q],
            W_K=[q(w) for w in self.W_K],
            W_V=[q(w) for w in self.W_V],
            W_O=[q(w) for w in self.W_O],
            W_gate=[q(w) for w in self.W_gate],
            W_down=[q(w) for w in self.W_down],
            W_patch=q(self.W_patch),
            pos_embed=q(self.pos_embed),
            cls_token=q(self.cls_token),
            W_head=q(self.W_head),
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
    """
    H, W, C = img_norm.shape
    P = cfg.patch_size
    n_h, n_w = H // P, W // P
    patches = []
    for ph in range(n_h):
        for pw in range(n_w):
            patch = img_norm[ph*P:(ph+1)*P, pw*P:(pw+1)*P, :]
            patches.append(patch.ravel())
    return np.stack(patches, axis=0)   # (n_patches, P*P*C)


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

def _float_block(x: np.ndarray, weights: VitTinyWeights,
                 layer: int, cfg: VitTinyCfg) -> np.ndarray:
    """
    One encoder block — pure float, RMSNorm per N=8 group, no biases.
    x: (seq_len, dim) float32  — modified in place (residual); also returned.
    """
    # Pre-attention RMSNorm
    X_norm = np.stack([_rmsnorm_vec(x[s]) for s in range(cfg.seq_len)])

    # QKV projections
    Q = X_norm @ weights.W_Q[layer].T    # (seq, dim)
    K = X_norm @ weights.W_K[layer].T
    V = X_norm @ weights.W_V[layer].T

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
    proj = head_out @ weights.W_O[layer].T
    x = x + proj

    # Pre-FFN RMSNorm
    X_norm2 = np.stack([_rmsnorm_vec(x[s]) for s in range(cfg.seq_len)])

    # FFN: GELU gate then down projection + residual
    ffn_h   = _float_gelu(X_norm2 @ weights.W_gate[layer].T)
    ffn_out = ffn_h @ weights.W_down[layer].T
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
    x_p = patches @ weights.W_patch.T           # (196, 192)

    # Prepend CLS token + add positional embeddings
    x = np.vstack([weights.cls_token[None], x_p]) + weights.pos_embed  # (197, 192)

    # 12 encoder blocks
    for i in range(cfg.n_layers):
        x = _float_block(x, weights, i, cfg)

    # Classification head (on CLS token, no final norm — approximation)
    logits = x[0] @ weights.W_head.T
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


def forward_int8(img_uint8: np.ndarray,
                 weights: VitTinyWeights,
                 scales: VitTinyScales,
                 cfg: VitTinyCfg = VIT_TINY_CFG,
                 patch_scale_x: Optional[float] = None,
                 stats: Optional[dict] = None) -> np.ndarray:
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
    Returns   : (n_classes,) float32 logits (head runs in float)
    """
    from models.vit_block import VitBlockCfg, VitBlockWeights, forward
    from infra.quant import quant as _quant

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

    # CLS token + positional embeddings (in INT8, saturating add)
    cls_int8 = weights.cls_token.astype(np.int8)
    pos_int8 = weights.pos_embed.astype(np.int8)
    x = np.vstack([cls_int8[None], x_p]) + pos_int8
    x = np.clip(x, -128, 127).astype(np.int8)   # (197, 192) int8

    # 12 encoder blocks via vit_block.forward()
    for i in range(cfg.n_layers):
        blk_cfg = VitBlockCfg(
            seq_len=cfg.seq_len, dim=cfg.dim,
            n_heads=cfg.n_heads, ffn_dim=cfg.ffn_dim,
            proj_mult=scales.proj_mult[i],       proj_shift=scales.proj_shift[i],
            score_mult=scales.score_mult[i],     score_shift=scales.score_shift[i],
            attn_mult=scales.attn_mult[i],       attn_shift=scales.attn_shift[i],
            oproj_mult=scales.oproj_mult[i],     oproj_shift=scales.oproj_shift[i],
            ffn_gate_mult=scales.ffn_gate_mult[i], ffn_gate_shift=scales.ffn_gate_shift[i],
            ffn_down_mult=scales.ffn_down_mult[i], ffn_down_shift=scales.ffn_down_shift[i],
        )
        blk_w = VitBlockWeights(
            W_Q=weights.W_Q[i],   W_K=weights.W_K[i],
            W_V=weights.W_V[i],   W_O=weights.W_O[i],
            W_gate=weights.W_gate[i], W_down=weights.W_down[i],
        )
        layer_stats = {} if stats is not None else None
        x = forward(x, blk_w, blk_cfg, stats=layer_stats)
        if stats is not None:
            stats[i] = layer_stats

    # Classification head (float, using CLS token)
    logits = x[0].astype(np.float32) @ weights.W_head.T
    return logits
