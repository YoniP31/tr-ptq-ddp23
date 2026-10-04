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

    def quantize(self, patch_scale=None) -> "VitTinyWeights":
        """Per-tensor max-abs INT8 quantization of all weight matrices.

        patch_scale: the calibrated (now per-channel, shape (dim,)) scale
            forward_int8()'s patch-embed matmul output (x_p) requantizes to
            (OP_SCALES['patch_embed'], from calibrate_vit_tiny.py). If given,
            pos_embed and cls_token are quantized to THIS scale instead of
            their own independent max(|w|)/127 -- required for correctness,
            since forward_int8()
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
    """Per-layer INT8 requantizer scales. Lists have n_layers elements.

    Per docs/vit_inference_completion_plan.md's root-cause finding (a single
    per-tensor scale for a whole activation tensor was the dominant cause of
    0% top-1; per-channel matches the validated 84% oracle),
    patch/proj/oproj/ffn_gate/ffn_down's mult/shift/op-scale are now
    PER-CHANNEL: each entry below is an array (length VIT_DIM, or VIT_FFN_DIM
    for ffn_gate) instead of a single int/float. score/attn/ln1/ln2 stay
    scalar -- see calibrate_vit_tiny.py's process_linear()/
    _derive_score_scales() docstrings for why each one does or doesn't vary
    by channel. Defaults below are plain scalars purely so an un-calibrated
    VitTinyScales() still constructs and broadcasts sanely; real values
    (arrays) come from tools/data/scales.py via _scales_from_table().
    """
    patch_mult:  object = 1;  patch_shift:  object = 14   # patch embedding (per-channel arrays)
    proj_mult:   List[object] = field(default_factory=lambda: [1]*12)    # UNUSED by forward_int8 now
    proj_shift:  List[object] = field(default_factory=lambda: [14]*12)   # (kept for the diagnostic
                                                                          # scripts in vit_accuracy/ that
                                                                          # still read it directly)
    # Q, K, V EACH get their own per-channel scale (NOT one shared array):
    # index c in Q and index c in K are different features (different rows
    # of the fused weight), so forcing them to share a per-channel scale
    # (what proj_mult above did, generalizing the original scalar "unified
    # scale for proj" design) systematically starves whichever of the two
    # has the smaller natural range at that index -- exactly the kind of
    # error a dot product (Q.K) amplifies catastrophically. Confirmed by
    # direct measurement: scalar Q/K (single shared scale, no per-index
    # mismatch) through the exact same flash_attn_query + calibrated
    # score/attn scales gave 0.95 correlation with float attention output;
    # the shared-per-channel version gave 0.05. See
    # docs/vit_inference_completion_plan.md.
    projQ_mult:  List[object] = field(default_factory=lambda: [1]*12)
    projQ_shift: List[object] = field(default_factory=lambda: [14]*12)
    projK_mult:  List[object] = field(default_factory=lambda: [1]*12)
    projK_shift: List[object] = field(default_factory=lambda: [14]*12)
    projV_mult:  List[object] = field(default_factory=lambda: [1]*12)
    projV_shift: List[object] = field(default_factory=lambda: [14]*12)
    projQ_scale: List[object] = field(default_factory=lambda: [1.0]*12)
    projK_scale: List[object] = field(default_factory=lambda: [1.0]*12)
    projV_scale: List[object] = field(default_factory=lambda: [1.0]*12)
    score_mult:  List[int] = field(default_factory=lambda: [1]*12)       # scalar (token-pair axis)
    score_shift: List[int] = field(default_factory=lambda: [13]*12)
    attn_mult:   List[int] = field(default_factory=lambda: [1]*12)       # scalar (analytic)
    attn_shift:  List[int] = field(default_factory=lambda: [7]*12)
    oproj_mult:  List[object] = field(default_factory=lambda: [1]*12)    # per-channel arrays
    oproj_shift: List[object] = field(default_factory=lambda: [14]*12)
    ffn_gate_mult:  List[object] = field(default_factory=lambda: [1]*12)  # per-channel arrays
    ffn_gate_shift: List[object] = field(default_factory=lambda: [14]*12)
    ffn_down_mult:  List[object] = field(default_factory=lambda: [1]*12)  # per-channel arrays
    ffn_down_shift: List[object] = field(default_factory=lambda: [14]*12)

    # Float scale_y per op -- for software bias-add (dequant -> add -> requant
    # around the matmul HW) and, now, for the residual stream's own running
    # scale (see forward_int8). Per-channel arrays, except where noted.
    # See calibrate_vit_tiny.py's op_scales.
    patch_scale: object = 1.0
    proj_scale:  List[object] = field(default_factory=lambda: [1.0]*12)
    oproj_scale: List[object] = field(default_factory=lambda: [1.0]*12)
    fc1_scale:   List[object] = field(default_factory=lambda: [1.0]*12)
    fc2_scale:   List[object] = field(default_factory=lambda: [1.0]*12)

    # Float scale for each software-LayerNorm's requantized int8 output. See
    # calibrate_vit_tiny.py's ln_scales. ln1/ln2 are SCALAR (their only
    # consumer is a channel-contracting matmul); final_norm is PER-CHANNEL
    # (its consumer, the classification head, runs in float).
    ln1_scale: List[float] = field(default_factory=lambda: [1.0]*12)
    ln2_scale: List[float] = field(default_factory=lambda: [1.0]*12)
    final_norm_scale: object = 1.0

    # Scalar scale Q/K must be rescaled to (dequant their real per-channel
    # proj_scale, requant to this) right before the attention score dot
    # product -- the "attention score" exception from
    # docs/vit_inference_completion_plan.md (the dot product contracts over
    # head_dim, Q/K's channel axis). See calibrate_vit_tiny.py's
    # _derive_score_scales. Defaults to 1.0 (a no-op-ish fallback) only for
    # an un-calibrated VitTinyScales(); real callers must populate these from
    # OP_SCALES[f"L{i}_score_in_Q/K"].
    score_in_scale_Q: List[float] = field(default_factory=lambda: [1.0]*12)
    score_in_scale_K: List[float] = field(default_factory=lambda: [1.0]*12)

    # Scalar scale attention's output (head_out, carrying V's per-channel
    # scale) must be rescaled to right before the O-proj matmul -- same
    # exception as score_in_scale_Q/K, just for O-proj's input instead of
    # the score dot product. See calibrate_vit_tiny.py's
    # op_scales[f"{key_out}_in"] export in process_linear.
    oproj_in_scale: List[float] = field(default_factory=lambda: [1.0]*12)


def _layernorm_int8(x_int8_row: np.ndarray, weight: np.ndarray, bias: np.ndarray,
                    out_scale, eps: float = 1e-6, in_scale=None) -> np.ndarray:
    """
    Software LayerNorm on one token's int8 residual-stream vector.

    Mean-subtraction and variance-normalization are exactly invariant to the
    residual stream's (unknown, un-tracked) absolute int8 scale -- if x' = c*x
    for a SINGLE SHARED c>0, (x'-mean(x'))/std(x') == (x-mean(x))/std(x) -- so
    this can operate directly on the raw int8 values without needing that
    scale. Only the affine step (learned float weight/bias) and the final
    requantization need an explicit scale (out_scale, from
    calibrate_vit_tiny.py's ln_scales, chosen to match what the downstream
    matmul's calibration assumed).

    in_scale: the residual stream's scale, if it is PER-CHANNEL rather than a
    single shared scalar (see docs/vit_inference_completion_plan.md -- the
    residual stream now carries the per-channel scale of whichever op last
    wrote it, e.g. oproj_scale/fc2_scale). The invariance above does NOT hold
    per-channel (x'[d] = c[d]*x[d] with a DIFFERENT c per channel skews
    mean/var computed directly on the raw codes), so when in_scale is given,
    x is dequantized to float with it FIRST, and mean/var are computed on the
    true float values instead. Defaults to None (old per-tensor behaviour,
    unchanged) for the diagnostic scripts that still call this directly with
    a uniformly-scaled x. out_scale can be scalar (ln1/ln2 -- feeds a
    channel-contracting matmul, see calibrate_vit_tiny.py) or per-channel
    (final_norm -- feeds the float classification head); both broadcast
    correctly below.

    This mirrors what should run on the RISC-V core (not the XBOX HW
    sequencer): the HW only has an RMSNorm-per-8-group primitive, which was
    measured to collapse accuracy to 0% for this checkpoint's actual weights
    -- see docs/known_issues.md.
    """
    if in_scale is None:
        x = x_int8_row.astype(np.float64)
    else:
        x = x_int8_row.astype(np.float64) * np.asarray(in_scale, np.float64)
    m = x.mean()
    v = x.var()
    y = (x - m) / np.sqrt(v + eps) * weight + bias
    return np.clip(np.round(y / out_scale), -128, 127).astype(np.int8)


def _add_bias_int8(y_int8: np.ndarray, bias_float: np.ndarray, scale) -> np.ndarray:
    """Add a float bias to an int8 tensor via dequant(scale) -> add -> requant(scale),
    computed in software (RISC-V core), matching how _layernorm_int8 requantizes.
    scale may be scalar or per-channel -- both broadcast correctly since
    y_int8's own scale (by construction, it's this op's own calibrated
    requantizer output) already equals `scale`."""
    y = y_int8.astype(np.float64) * scale + bias_float
    return np.clip(np.round(y / scale), -128, 127).astype(np.int8)


def _rescale_to(x_i8: np.ndarray, in_scale, out_scale) -> np.ndarray:
    """Dequantize x_i8 with in_scale (scalar or per-channel) then requantize
    to out_scale (which may use a different, e.g. scalar, scale) -- rescales
    an activation across a scale-CHANGING boundary. Used for the two
    "exceptions" in docs/vit_inference_completion_plan.md: an op's output is
    per-channel (in_scale), but its very next use contracts over the channel
    axis (the attention score dot product specifically; linear-projection
    inputs are handled by never leaving the scalar ln1/ln2 domain in the
    first place, see calibrate_vit_tiny.py), so it must be re-presented at a
    single scalar scale (out_scale) just for that one step."""
    y = x_i8.astype(np.float64) * np.asarray(in_scale, np.float64)
    return np.clip(np.round(y / out_scale), -127, 127).astype(np.int8)


def _add_residual_pc(a_i8: np.ndarray, a_scale, b_i8: np.ndarray, b_scale,
                     out_scale) -> np.ndarray:
    """Residual add of two int8 tensors that may carry DIFFERENT (and
    possibly per-channel) scales -- generalizes tr_add()/saturating_add() for
    this case via dequant(a_scale) + dequant(b_scale) -> requant(out_scale).

    Needed once the residual stream and each op's output use their own
    per-channel scale (see docs/vit_inference_completion_plan.md): a plain
    raw-int8 saturating_add is only valid when both operands already share
    one scale (as pos_embed/cls_token were fixed to share patch_scale, see
    fix_pos_embed_cls_scale) -- here they generally don't, so this always
    goes through float rather than only a bug-fixed special case.
    out_scale: the scale the SUM is requantized to, becoming the residual
    stream's new current scale going forward (the caller picks this -- see
    forward_int8, which reuses the op that just fed the add, e.g. oproj_scale,
    fc2_scale, patch_scale).
    """
    y = a_i8.astype(np.float64) * np.asarray(a_scale, np.float64) \
      + b_i8.astype(np.float64) * np.asarray(b_scale, np.float64)
    return np.clip(np.round(y / np.asarray(out_scale, np.float64)), -128, 127).astype(np.int8)


def _vit_block_int8(x: np.ndarray, x_scale, weights: "VitTinyWeights", scales: "VitTinyScales",
                    cfg: "VitTinyCfg", i: int,
                    layer_stats: Optional[dict] = None):
    """One ViT-Tiny encoder block (layer index `i`), matching tr_vit_block_ddr()
    firmware behaviour. x: (seq_len, dim) int8, all tokens, currently at the
    PER-CHANNEL scale x_scale (dim,) -- the scale of whichever op last wrote
    the residual stream (patch_scale initially, then oproj_scale/fc2_scale
    each block; see forward_int8). Returns (x_new, x_new_scale): x_new_scale
    is fc2_scale[i], the new current residual-stream scale.

    Per-channel activation scales (per
    docs/vit_inference_completion_plan.md's root-cause finding) now apply
    EVERYWHERE except the two "exceptions": right before a matmul that
    contracts over the channel axis (every linear projection's activation
    input, and the attention score Q.K dot product), an op's output is
    re-presented at the single scalar scale that matmul's own calibration
    assumed, discarding the per-channel scale for that one step. See
    _rescale_to / calibrate_vit_tiny.py's process_linear and
    _derive_score_scales docstrings for the reasoning in each case.

    Extracted out of forward_int8()'s loop body so debug tooling
    (deep_debug_reference.py) can run a real block (e.g. block 1) on its
    own, reusing the exact same, validated math instead of re-deriving it --
    see that script's block-1 boundary check.
    layer_stats: optional dict (forward_int8's stats[i]); if given, this
    still records 'pre_ffn' Σx² samples at the same point in the block
    forward_int8's un-extracted version used to (post-attention-residual,
    pre-FFN-LayerNorm) -- extracting this loop body changed WHERE that
    collection call site lives, not WHEN it fires relative to the math.
    """
    from infra.quant import matmul_q
    from infra.tr_math_hw import gelu_hw
    from models.flash_attn import FlashAttnCfg, flash_attn_query

    # Pre-attention LayerNorm: dequant x with its real (per-channel) scale to
    # compute mean/var correctly, output stays at the SCALAR ln1_scale (feeds
    # the channel-contracting QKV matmul -- no per-channel storage in between).
    X_norm = np.stack([_layernorm_int8(x[s], weights.norm1_weight[i], weights.norm1_bias[i],
                                       scales.ln1_scale[i], in_scale=x_scale)
                       for s in range(cfg.seq_len)])
    # Q, K, V each use their OWN per-channel scale (projQ/K/V_mult/shift),
    # not a shared one -- see VitTinyScales' projQ_mult docstring for why.
    Q = np.stack([matmul_q(weights.W_Q[i], X_norm[s], scales.projQ_mult[i], scales.projQ_shift[i])
                 for s in range(cfg.seq_len)])
    K = np.stack([matmul_q(weights.W_K[i], X_norm[s], scales.projK_mult[i], scales.projK_shift[i])
                 for s in range(cfg.seq_len)])
    V = np.stack([matmul_q(weights.W_V[i], X_norm[s], scales.projV_mult[i], scales.projV_shift[i])
                 for s in range(cfg.seq_len)])
    Q = _add_bias_int8(Q, weights.b_Q[i], scales.projQ_scale[i])
    K = _add_bias_int8(K, weights.b_K[i], scales.projK_scale[i])
    V = _add_bias_int8(V, weights.b_V[i], scales.projV_scale[i])

    # Attention-score exception: Q/K are per-channel (projQ/K_scale[i]) but
    # the score dot product contracts over head_dim (their channel axis) --
    # rescale both to the scalar scores the calibration actually assumed.
    # V needs no such rescale: attn@V contracts over SEQUENCE, so V's
    # per-channel scale factors out cleanly per output channel, and
    # flash_attn_query's own output ends up at that same per-channel scale.
    Q_sc = _rescale_to(Q, scales.projQ_scale[i], scales.score_in_scale_Q[i])
    K_sc = _rescale_to(K, scales.projK_scale[i], scales.score_in_scale_K[i])

    # Multi-head flash attention (HW-equivalent)
    fa_cfg = FlashAttnCfg(seq_len=cfg.seq_len, head_dim=cfg.head_dim,
                          score_mult=scales.score_mult[i], score_shift=scales.score_shift[i],
                          attn_mult=scales.attn_mult[i],   attn_shift=scales.attn_shift[i])
    head_out = np.zeros_like(x)
    for h in range(cfg.n_heads):
        hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
        K_h   = K_sc[:, hb:he].copy()
        V_h_T = V[:, hb:he].T.copy()
        for s in range(cfg.seq_len):
            head_out[s, hb:he] = flash_attn_query(Q_sc[s, hb:he], K_h, V_h_T, fa_cfg)
    # head_out inherits V's per-channel scale (projV_scale[i]) -- see docstring.

    # O-proj exception: head_out carries V's per-channel scale, but O-proj
    # contracts over its channel axis too -- rescale to the scalar scale
    # O-proj's calibration assumed, same pattern as the score rescale above.
    head_out_sc = _rescale_to(head_out, scales.projV_scale[i], scales.oproj_in_scale[i])

    # Output projection (HW matmul) + per-channel bias + residual.
    proj = np.stack([matmul_q(weights.W_O[i], head_out_sc[s], scales.oproj_mult[i], scales.oproj_shift[i])
                    for s in range(cfg.seq_len)])
    proj = _add_bias_int8(proj, weights.b_O[i], scales.oproj_scale[i])
    # x (at x_scale) + proj (at oproj_scale[i]) -> requantize to oproj_scale[i],
    # which becomes the residual stream's new current scale.
    x = _add_residual_pc(x, x_scale, proj, scales.oproj_scale[i], scales.oproj_scale[i])
    x_scale = scales.oproj_scale[i]

    if layer_stats is not None:
        for s in range(cfg.seq_len):
            for g in range(cfg.dim // 8):
                grp = x[s, g*8:(g+1)*8].astype(np.int32)
                layer_stats.setdefault('pre_ffn', []).append(int(np.sum(grp ** 2)))

    # Pre-FFN LayerNorm (software, dequant with x_scale) + FFN gate (HW matmul
    # + bias) + GELU (HW, fixed domain) + down (HW matmul + bias) + residual.
    X_norm2 = np.stack([_layernorm_int8(x[s], weights.norm2_weight[i], weights.norm2_bias[i],
                                        scales.ln2_scale[i], in_scale=x_scale)
                        for s in range(cfg.seq_len)])
    pre_gelu = np.stack([matmul_q(weights.W_gate[i], X_norm2[s], scales.ffn_gate_mult[i], scales.ffn_gate_shift[i])
                         for s in range(cfg.seq_len)])
    # fc1_scale is forced to HW_GELU_SCALE (every channel, same value) by
    # calibrate_vit_tiny.py -- gelu_hw()'s fixed Q4.4 domain, not covariant
    # with any per-channel calibration choice.
    pre_gelu = _add_bias_int8(pre_gelu, weights.b_gate[i], scales.fc1_scale[i])
    ffn_h = gelu_hw(pre_gelu)
    ffn_out = np.stack([matmul_q(weights.W_down[i], ffn_h[s], scales.ffn_down_mult[i], scales.ffn_down_shift[i])
                       for s in range(cfg.seq_len)])
    ffn_out = _add_bias_int8(ffn_out, weights.b_down[i], scales.fc2_scale[i])
    x = _add_residual_pc(x, x_scale, ffn_out, scales.fc2_scale[i], scales.fc2_scale[i])
    x_scale = scales.fc2_scale[i]
    return x, x_scale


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
    from infra.quant import matmul_q, saturating_add
    from infra.tr_math_hw import gelu_hw
    from models.flash_attn import FlashAttnCfg, flash_attn_query

    if patch_scale_x is None:
        patch_scale_x = patch_input_scale()

    img = preprocess(img_uint8)
    patches = extract_patches(img, cfg)   # (196, 768) float

    # Patch embedding: quantise patches to INT8 (same scale gen_image.py uses
    # for the firmware's DDR image stream), then INT8xINT8 matmul + requant —
    # matching the on-device tr_matmul_ddr(DDR_ADDR_W_PATCH, ...) call.
    # Per-token (via matmul_q, same as every other op below) rather than one
    # batched quant() call, since patch_mult/shift are now per-channel.
    patch_i8 = np.clip(np.round(patches / patch_scale_x), -127, 127).astype(np.int8)
    x_p = np.stack([matmul_q(weights.W_patch, patch_i8[p], scales.patch_mult, scales.patch_shift)
                   for p in range(patch_i8.shape[0])])   # (196, 192) int8, per-channel scale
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
    #
    # Raw saturating_add (not _add_residual_pc) is still valid here: x_p and
    # pos_embed/cls_token share the SAME per-channel scale (patch_scale) by
    # construction -- fix_pos_embed_cls_scale() rescaled pos_embed/cls_token
    # to it specifically so this one add wouldn't need to go through float.
    cls_int8 = weights.cls_token.astype(np.int8)
    pos_int8 = weights.pos_embed.astype(np.int8)
    x = saturating_add(np.vstack([cls_int8[None], x_p]), pos_int8)
    x_scale = scales.patch_scale   # residual stream's current (per-channel) scale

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

        x, x_scale = _vit_block_int8(x, x_scale, weights, scales, cfg, i, layer_stats=layer_stats)

        if stop_after_block is not None and i == stop_after_block:
            return x

    # Final LayerNorm (software, dequant with x_scale) then classification
    # head (float). final_norm_scale is per-channel (no exception needed --
    # the head matmul below runs in float either way).
    x_cls_norm_i8 = _layernorm_int8(x[0], weights.norm_weight, weights.norm_bias,
                                    scales.final_norm_scale, in_scale=x_scale)
    x_cls_float = x_cls_norm_i8.astype(np.float32) * np.asarray(scales.final_norm_scale, np.float32)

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


# ── INT8 forward pass, FLOAT residual stream (exploratory) ──────────────────
#
# forward_int8()/_vit_block_int8() above PERSIST the residual stream x as a
# raw int8 array (+ scale) across every op and every block. Investigation
# (docs/vit_inference_completion_plan.md) found this is what actually breaks
# attention: each op's own int8 quantization is individually fine (matches a
# validated external BERT/GLUE int8-softmax+int8-GELU reference), but
# persisting x in low precision lets every layer's error compound into the
# next, and attention's softmax amplifies that compounding error sharply --
# measured at 0.54 correlation at block 0 alone, decaying to ~0 by block 7.
#
# forward_int8_float_residual()/_vit_block_float_residual() below keep x in
# FLOAT between every op (never persisting a raw int8 array across the
# residual add or into the next op) while still running every individual op
# through its own REAL, calibrated int8 quantize -> compute -> dequantize
# (the same matmul_q/gelu_hw/flash_attn_query hardware-equivalent models,
# same per-channel calibration, same two exceptions) -- only the
# PERSISTENCE changes. Measured: 0.96-1.00 correlation per block, holding
# through at least two chained blocks.
#
# This does not (yet) match what the real firmware's DDR layout does between
# blocks -- per the user, that's a deliberate, temporary scope choice: get a
# working high-accuracy INT8 nonlinear-function pipeline first, then
# revisit what precision the residual stream needs to actually persist at
# in hardware. Kept as a separate function (not a rewrite of forward_int8)
# so existing callers (export_vit_tiny.py, gen_image.py, the vit_accuracy/
# diagnostic scripts) are unaffected.

def _vit_block_float_residual(x: np.ndarray, weights: "VitTinyWeights", scales: "VitTinyScales",
                              cfg: "VitTinyCfg", i: int,
                              layer_stats: Optional[dict] = None) -> np.ndarray:
    """One encoder block, residual stream x kept in FLOAT (seq_len, dim)
    throughout -- no persisted int8 array, no tracked per-channel scale
    carried across the residual add. Every op still quantizes its own
    input/output at its REAL calibrated precision internally (matmul_q,
    gelu_hw, flash_attn_query -- identical primitives and calibration to
    _vit_block_int8), it just never PERSISTS that int8 representation past
    its own op. See module-level comment above for why."""
    from infra.quant import matmul_q
    from infra.tr_math_hw import gelu_hw
    from models.flash_attn import FlashAttnCfg, flash_attn_query

    def to_i8(y, scale):
        return np.clip(np.round(y / scale), -127, 127).astype(np.int8)

    # Pre-attention LayerNorm: float in, float out (mean/var already exact
    # float here); momentarily quantized only for the matmul below.
    X_norm_f = np.stack([_layernorm_vec(x[s], weights.norm1_weight[i], weights.norm1_bias[i])
                        for s in range(cfg.seq_len)])
    X_norm_i8 = to_i8(X_norm_f, scales.ln1_scale[i])

    Q_i8 = np.stack([matmul_q(weights.W_Q[i], X_norm_i8[s], scales.projQ_mult[i], scales.projQ_shift[i])
                     for s in range(cfg.seq_len)])
    K_i8 = np.stack([matmul_q(weights.W_K[i], X_norm_i8[s], scales.projK_mult[i], scales.projK_shift[i])
                     for s in range(cfg.seq_len)])
    V_i8 = np.stack([matmul_q(weights.W_V[i], X_norm_i8[s], scales.projV_mult[i], scales.projV_shift[i])
                     for s in range(cfg.seq_len)])
    # Dequantize immediately -- Q/K/V are FLOAT from here (bias added in float).
    Q = Q_i8.astype(np.float64) * scales.projQ_scale[i] + weights.b_Q[i]
    K = K_i8.astype(np.float64) * scales.projK_scale[i] + weights.b_K[i]
    V = V_i8.astype(np.float64) * scales.projV_scale[i] + weights.b_V[i]

    # Attention-score exception (same reasoning as _vit_block_int8): rescale
    # Q/K to the scalar scale the score calibration assumed, right before the
    # real int8 dot product + flash_attn_query. V needs no rescale.
    Q_sc = to_i8(Q, scales.score_in_scale_Q[i])
    K_sc = to_i8(K, scales.score_in_scale_K[i])
    V_for_attn = to_i8(V, scales.projV_scale[i])

    fa_cfg = FlashAttnCfg(seq_len=cfg.seq_len, head_dim=cfg.head_dim,
                          score_mult=scales.score_mult[i], score_shift=scales.score_shift[i],
                          attn_mult=scales.attn_mult[i],   attn_shift=scales.attn_shift[i])
    head_out_i8 = np.zeros_like(V_for_attn)
    for h in range(cfg.n_heads):
        hb, he = h * cfg.head_dim, (h + 1) * cfg.head_dim
        K_h   = K_sc[:, hb:he].copy()
        V_h_T = V_for_attn[:, hb:he].T.copy()
        for s in range(cfg.seq_len):
            head_out_i8[s, hb:he] = flash_attn_query(Q_sc[s, hb:he], K_h, V_h_T, fa_cfg)
    # Dequantize immediately -- head_out inherits V's per-channel scale.
    head_out = head_out_i8.astype(np.float64) * scales.projV_scale[i]

    # O-proj exception: rescale head_out to the scalar O-proj calibration
    # assumed, real matmul, dequantize, FLOAT residual add.
    head_out_sc = to_i8(head_out, scales.oproj_in_scale[i])
    proj_i8 = np.stack([matmul_q(weights.W_O[i], head_out_sc[s], scales.oproj_mult[i], scales.oproj_shift[i])
                       for s in range(cfg.seq_len)])
    proj = proj_i8.astype(np.float64) * scales.oproj_scale[i] + weights.b_O[i]
    x = x + proj   # FLOAT residual add -- x never touches int8 here

    if layer_stats is not None:
        for s in range(cfg.seq_len):
            for g in range(cfg.dim // 8):
                grp = to_i8(x[s, g*8:(g+1)*8], scales.oproj_scale[i]).astype(np.int32)
                layer_stats.setdefault('pre_ffn', []).append(int(np.sum(grp ** 2)))

    # Pre-FFN LayerNorm, FFN gate (real matmul) + GELU (real HW, fixed
    # domain) + FFN down (real matmul), FLOAT residual add.
    X_norm2_f = np.stack([_layernorm_vec(x[s], weights.norm2_weight[i], weights.norm2_bias[i])
                         for s in range(cfg.seq_len)])
    X_norm2_i8 = to_i8(X_norm2_f, scales.ln2_scale[i])
    pre_gelu_i8 = np.stack([matmul_q(weights.W_gate[i], X_norm2_i8[s], scales.ffn_gate_mult[i], scales.ffn_gate_shift[i])
                           for s in range(cfg.seq_len)])
    pre_gelu_f = pre_gelu_i8.astype(np.float64) * scales.fc1_scale[i] + weights.b_gate[i]
    # fc1_scale is forced to HW_GELU_SCALE (gelu_hw()'s fixed Q4.4 domain).
    pre_gelu_i8b = to_i8(pre_gelu_f, scales.fc1_scale[i])
    ffn_h = gelu_hw(pre_gelu_i8b).astype(np.float64) * scales.fc1_scale[i]

    ffn_h_i8 = to_i8(ffn_h, scales.fc1_scale[i])
    ffn_out_i8 = np.stack([matmul_q(weights.W_down[i], ffn_h_i8[s], scales.ffn_down_mult[i], scales.ffn_down_shift[i])
                          for s in range(cfg.seq_len)])
    ffn_out = ffn_out_i8.astype(np.float64) * scales.fc2_scale[i] + weights.b_down[i]
    x = x + ffn_out   # FLOAT residual add

    return x


def forward_int8_float_residual(img_uint8: np.ndarray,
                                weights: VitTinyWeights,
                                scales: VitTinyScales,
                                cfg: VitTinyCfg = VIT_TINY_CFG,
                                patch_scale_x: Optional[float] = None,
                                stats: Optional[dict] = None,
                                stop_after_block: Optional[int] = None) -> np.ndarray:
    """Same as forward_int8(), except the residual stream is kept in FLOAT
    throughout (see _vit_block_float_residual's docstring and the module
    comment above it for why). img_uint8 : (224, 224, 3) uint8. Returns
    (n_classes,) float32 logits, unless stop_after_block is set, in which
    case (seq_len, dim) float."""
    from infra.quant import matmul_q

    if patch_scale_x is None:
        patch_scale_x = patch_input_scale()

    img = preprocess(img_uint8)
    patches = extract_patches(img, cfg)

    def to_i8(y, scale):
        return np.clip(np.round(y / scale), -127, 127).astype(np.int8)

    patch_i8 = to_i8(patches, patch_scale_x)
    x_p_i8 = np.stack([matmul_q(weights.W_patch, patch_i8[p], scales.patch_mult, scales.patch_shift)
                      for p in range(patch_i8.shape[0])])
    x_p = x_p_i8.astype(np.float64) * scales.patch_scale + weights.b_patch   # FLOAT from here

    # CLS token + positional embeddings -- weights.cls_token/pos_embed are
    # the int8 arrays rescaled to patch_scale by fix_pos_embed_cls_scale();
    # dequantize them here since we're staying in float, not re-using the
    # raw-int8-add trick (which only worked because both sides shared a scale).
    cls_f = weights.cls_token.astype(np.float64) * scales.patch_scale
    pos_f = weights.pos_embed.astype(np.float64) * scales.patch_scale
    x = np.vstack([cls_f[None], x_p]) + pos_f

    for i in range(cfg.n_layers):
        layer_stats = None
        if stats is not None:
            layer_stats = {}
            for s in range(cfg.seq_len):
                for g in range(cfg.dim // 8):
                    grp = to_i8(x[s, g*8:(g+1)*8], scales.patch_scale).astype(np.int32)
                    layer_stats.setdefault('pre_attn', []).append(int(np.sum(grp ** 2)))
            stats[i] = layer_stats

        x = _vit_block_float_residual(x, weights, scales, cfg, i, layer_stats=layer_stats)

        if stop_after_block is not None and i == stop_after_block:
            return x

    # Final LayerNorm (float in/out) then classification head (float).
    x_cls_norm_f = _layernorm_vec(x[0], weights.norm_weight, weights.norm_bias)
    x_cls_i8 = to_i8(x_cls_norm_f, scales.final_norm_scale)
    x_cls_float = x_cls_i8.astype(np.float32) * np.asarray(scales.final_norm_scale, np.float32)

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
