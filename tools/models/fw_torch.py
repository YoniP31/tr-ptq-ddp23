"""tools/models/fw_torch.py -- the Llama-3.2-1B firmware dataflow (tools/models/layer_fw.py, fw_model.py) as batched PyTorch, for all
positions of many windows at once. Self-contained: needs only the DDR image (export_fw_model.py), the tables of export_tables.py and torch.

Every operator of the shared VPU can be switched to its exact float counterpart, so each approximation is measured alone:

  rms     'hw'   VPU RMSNorm (dynamic int8 code, integer sum of squares, inverse-rms table)    | 'exact'  float RMSNorm
  swiglu  'hw'   two-pass VPU SwiGLU (Q4.4 gate code, sigma table, dynamic row gain)           | 'exact'  float silu(gate) * up
  attn    'hw'   static int8 q/k/v, Q4.4 score codes, VPU 8-key tiles, integer log-sum-exp, P.V
          'qc'   static int8 q/k/v, Q4.4 score codes, exact float softmax of the codes
          'q8'   static int8 q/k/v, exact float scores and softmax
          'fp'   float q/k/v and softmax (the BOS key/value, precomputed in the image, is dequantized)

The matmuls are always the firmware's (dynamic per-row int8 activations, int8 weights, exact int32 accumulators, float32 dequantization).
Position 0 is BOS: its key/value come from the image, its hidden state is never needed, so layers run on positions 1..N-1.
"""
import contextlib
import json
import math
import os
import re
from dataclasses import dataclass
from typing import Optional

import numpy as np
import torch

F32 = torch.float32
EXP16 = [round(65536 * math.exp(-d / 16)) for d in range(256)]
LNM12 = [round(4096 * math.log(1 + (k + 0.5) / 64)) for k in range(64)]
LN2_12 = 2839
EXP64 = [round(65536 * math.exp(-d / 64)) for d in range(1024)]      # Q4.6 softmax interface variant (sm_z_frac = 6, model only)
FW = 4


def rms_log2n(n: int) -> int:
    """ceil(log2 n): the RMS_LOG2N value (vpu_ops.rms_log2n)."""
    return max(int(n) - 1, 0).bit_length()


def rms_corr(n: int) -> float:
    """sqrt(n / 2^ceil(log2 n)) as the same float32 Newton iteration as vpu_ops.rms_corr and tr_llama.c::_rms_corr (1.0 for a power of two)."""
    r = np.float32(n) / np.float32(1 << rms_log2n(n))
    s = np.float32(1.0)
    for _ in range(6):
        s = np.float32(0.5) * (s + r / s)
    return float(s)


@dataclass(frozen=True)
class Ops:
    rms: str = "hw"
    swiglu: str = "hw"
    attn: str = "hw"
    rms_sites: tuple = ("ln1", "ln2", "final")      # norm sites that use `rms` (the others stay exact)
    rms_layers: Optional[tuple] = None              # layers whose ln1/ln2 use `rms` (None = all); the final norm ignores it
    sw_layers: Optional[tuple] = None               # layers whose SwiGLU uses `swiglu` (None = all)
    ko: tuple = ()                                  # knob overrides, ((name, value), ...): the table knobs of the model for this variant (leave-one-out studies)
    tbl: str = ""                                   # name of an alternative softmax ln16 table registered with Model.alt_ln16 ('' = the model's own)
    se: str = ""                                    # name of a static per-layer SwiGLU gain exponent registered with Model.static_e ('' = dynamic row gain)

    def tag(self):
        r = f"rms-{self.rms}"
        if self.rms_sites != ("ln1", "ln2", "final"):
            r += "@" + "+".join(self.rms_sites)
        if self.rms_layers is not None:
            r += "_L" + "+".join(map(str, self.rms_layers))
        s = f"swiglu-{self.swiglu}" + ("" if self.sw_layers is None else "_L" + "+".join(map(str, self.sw_layers)))
        t = f"{r}_{s}_attn-{self.attn}"
        if self.ko:
            t += "_ko-" + ",".join(f"{k}={v}" for k, v in self.ko)
        if self.tbl:
            t += f"_tbl-{self.tbl}"
        if self.se:
            t += f"_se-{self.se}"
        return t

    def rms_mode(self, L, site):
        if site not in self.rms_sites:
            return "exact"
        if site != "final" and self.rms_layers is not None and L not in self.rms_layers:
            return "exact"
        return self.rms

    def sw_mode(self, L):
        return "exact" if (self.sw_layers is not None and L not in self.sw_layers) else self.swiglu


def round_away(q):
    return torch.trunc(torch.where(q >= 0, q + 0.5, q - 0.5)).to(torch.int64)


def quant_dyn(v):
    """Per-row dynamic int8 quantization of float32 v (..., n): (int64 codes, float32 scale (..., 1))."""
    m = v.abs().amax(dim=-1, keepdim=True)
    s = torch.where(m > 0, m / torch.full_like(m, 127.0), torch.ones_like(m))     # tensor divisor: CUDA turns x / scalar into x * (1/scalar), not IEEE
    return round_away(v / s).clamp(-128, 127), s


class Image:
    """The DDR image of export_fw_model.py (model.bin + model_layout.json), parsed with numpy memmap."""

    def __init__(self, fw_dir):
        self.lay = json.load(open(os.path.join(fw_dir, "model_layout.json")))
        self.mm = np.memmap(os.path.join(fw_dir, "model.bin"), dtype=np.uint8, mode="r")

    def arr(self, off, dt, shape):
        n = int(np.prod(shape)) * np.dtype(dt).itemsize
        return self.mm[off:off + n].view(dt).reshape(shape)


class Model:
    def __init__(self, fw_dir, tables_path, device, stream=False):
        """stream=True keeps the layer weights and the LM head on the CPU and moves one layer (or one vocabulary block) to the device at a time
        (nll_all runs layer-major over all windows); for models whose int8 weights do not fit the device (Llama-3.1-8B on an 8 GB card)."""
        self.dev = device
        self.stream = stream
        self.probe = None                                  # diagnosis hook: {(layer, site): stats of max|x|/rms and the rms of the norm input} filled by rms()
        self.cap = None                                    # calibration hook: {layer: [max|q|, max|k|, max|v|] per head} filled by _layer
        im = Image(fw_dir)
        l = im.lay
        self.l = l
        self.hidden, self.ffn, self.H, self.Hkv, self.D, self.nl = l["hidden"], l["ffn"], l["heads"], l["kv_heads"], l["head_dim"], l["layers"]
        g = l["global"]
        t = lambda a: torch.from_numpy(np.ascontiguousarray(a)).to(device)
        self.embed_bits = torch.from_numpy(im.arr(g["embed"], np.uint16, (l["vocab"], l["hidden"])).astype(np.int32))   # CPU
        self.final_norm = t(im.arr(g["final_norm"], np.float32, (l["hidden"],)))
        tw = (lambda a: torch.from_numpy(np.ascontiguousarray(a))) if stream else t
        self.lm_w = tw(im.arr(g["lm_w"], np.int8, (l["vocab"], l["hidden"])))
        self.lm_s = tw(im.arr(g["lm_s"], np.float32, (l["vocab"],)))
        self.cos = t(im.arr(g["cos"], np.float32, (l["maxpos"], l["head_dim"])))
        self.sin = t(im.arr(g["sin"], np.float32, (l["maxpos"], l["head_dim"])))
        self.layers = []
        for L in range(self.nl):
            base, F = l["layer_offsets"][L], l["layer_fields"]
            a = lambda name, dt, shape: tw(im.arr(base + F[name], dt, shape))
            H, Hkv, D, h, f = self.H, self.Hkv, self.D, self.hidden, self.ffn
            self.layers.append(dict(
                ln1=a("ln1", np.float32, (h,)), ln2=a("ln2", np.float32, (h,)),
                wq=a("wq", np.int8, (H * D, h)), wk=a("wk", np.int8, (Hkv * D, h)), wv=a("wv", np.int8, (Hkv * D, h)), wo=a("wo", np.int8, (h, H * D)),
                wg=a("wg", np.int8, (f, h)), wu=a("wu", np.int8, (f, h)), wd=a("wd", np.int8, (h, f)),
                sq=a("sq", np.float32, (H * D,)), sk=a("sk", np.float32, (Hkv * D,)), sv=a("sv", np.float32, (Hkv * D,)), so=a("so", np.float32, (h,)),
                sg=a("sg", np.float32, (f,)), su=a("su", np.float32, (f,)), sd=a("sd", np.float32, (h,)),
                qscale=a("qscale", np.float32, (H,)), kscale=a("kscale", np.float32, (Hkv,)), vscale=a("vscale", np.float32, (Hkv,)),
                smult=a("smult", np.int32, (H,)).to(torch.int64),
                bos_k=a("bos_k", np.int8, (Hkv, D)).to(torch.int64), bos_v=a("bos_v", np.int8, (Hkv, D)).to(torch.int64)))
        tb = np.load(tables_path, allow_pickle=True)
        self.sigma = t(tb["sigma"]); self.rsq_tab = t(tb["rsq_tab"]) if "rsq_tab" in tb.files else None; self.rms_inv = t(tb["rms_inv"]); self.raw = t(tb["raw"]); self.ln16 = t(tb["ln16"])
        self.knobs = json.loads(str(tb["knobs"]))
        self.base_knobs, self.ln16_base = dict(self.knobs), self.ln16
        self.alt_ln16, self.static_e, self.se, self.rec_e = {}, {}, None, None
        self.diag = None; self.cur = None; self.cache = {}
        self.exp16 = torch.tensor(EXP16, dtype=torch.int64, device=device)
        self.lnm12 = torch.tensor(LNM12, dtype=torch.int64, device=device)
        self.raw6 = t(tb["raw6"]) if "raw6" in tb.files else None          # tables_hw_sm_q46.npz: exp backbone at FRAC_W = 6
        self.exp64 = torch.tensor(EXP64, dtype=torch.int64, device=device)

    # ------------------------------------------------------------------ matmul
    def imm(self, x8, W8):
        """(M,K) int64 codes in [-128,127] x int8 weights (N,K) -> exact int32 accumulators (M,N) as int64."""
        if x8.is_cuda:
            xs = x8.to(torch.int8)
            M = xs.shape[0]
            if M <= 16:
                xs = torch.cat([xs, xs.new_zeros(32 - M, xs.shape[1])]); 
            acc = torch._int_mm(xs, W8.t())[:M]
            return acc.to(torch.int64)
        return (x8.double() @ W8.t().double()).to(torch.int64)

    def linear(self, xn, W8, ws, chunk=4096):
        """firmware linear: dynamic int8 activations, exact accumulator, (acc * xs) * w_scale. xn: float32 (..., K)."""
        lead = xn.shape[:-1]
        x2 = xn.reshape(-1, xn.shape[-1])
        out = torch.empty(x2.shape[0], W8.shape[0], dtype=F32, device=xn.device)
        for i in range(0, x2.shape[0], chunk):
            x8, xs = quant_dyn(x2[i:i + chunk])
            out[i:i + chunk] = (self.imm(x8, W8).to(torch.int32).to(F32) * xs) * ws
        return out.reshape(*lead, W8.shape[0])

    def linear_q(self, x8, xs, W8, ws, chunk=4096):
        """linear on activations that are already int8 codes with a float32 row scale xs (..., 1): no second quantization."""
        lead = x8.shape[:-1]
        c2, s2 = x8.reshape(-1, x8.shape[-1]), xs.reshape(-1, 1)
        out = torch.empty(c2.shape[0], W8.shape[0], dtype=F32, device=x8.device)
        for i in range(0, c2.shape[0], chunk):
            out[i:i + chunk] = (self.imm(c2[i:i + chunk], W8).to(torch.int32).to(F32) * s2[i:i + chunk]) * ws
        return out.reshape(*lead, W8.shape[0])

    # ------------------------------------------------------------------ operators
    def rms(self, x, gamma, mode):
        """Hardware RMSNorm with the non-power-of-two correction applied last (float32), as in tr_llama.c::_rms; see _rms_core for the modes."""
        if self.probe is not None and self.cur is not None and self.cur[0] is not None:      # activation statistics of the norm input (diagnosis)
            xd = x.double(); r = xd.abs().amax(-1) / torch.sqrt((xd * xd).mean(-1) + 1e-5)
            pr = self.probe.setdefault(self.cur, {"n": 0, "clip": 0, "gt8": 0, "max": 0.0, "rmsq": []})
            pr["n"] += r.numel(); pr["clip"] += int((r > 15.99).sum()); pr["gt8"] += int((r > 8).sum()); pr["max"] = max(pr["max"], float(r.max()))
            pr["rmsq"].append(torch.sqrt((xd * xd).mean(-1)).flatten().float().cpu())
        out = self._rms_core(x, gamma, mode)
        c = rms_corr(x.shape[-1])
        if c == 1.0 or (mode[:-4] if mode.endswith("fold") else mode) in ("exact", "inq", "outq", "outclip", "outround"):
            return out
        return out * torch.tensor(c, dtype=F32, device=out.device)

    def _rms_core(self, x, gamma, mode):
        """mode: exact | hw | hwdyn (per-row output shift) | hwf3 / hwf2 (Q5.3 / Q6.2 output code) | and single-effect probes of the hardware path (everything else exact):
        inq (8-bit input code), outq / outclip / outround (Q4.4 output: round and clip / clip only / round only), inv (inverse-rms table)."""
        mode = mode[:-4] if mode.endswith("fold") else mode        # the final norm keeps its gamma
        if mode in ("exact", "inq", "outq", "outclip", "outround"):
            xin = x
            if mode == "inq":
                xc, sc = quant_dyn(x)
                xin = xc.to(F32) * sc
            x64 = xin.double()
            r = x64 / torch.sqrt((x64 * x64).mean(-1, keepdim=True) + 1e-5)
            if mode in ("outq", "outround"):
                r = torch.floor(r * 16.0 + 0.5)
                if mode == "outq":
                    r = r.clamp(-128, 127)
                r = r / 16.0
            elif mode == "outclip":
                r = r.clamp(-8.0, 127.0 / 16.0)
            return (r * gamma.double()).to(F32)
        K = self.knobs
        xc, sc = quant_dyn(x)
        n = x.shape[-1]
        sh = FW + rms_log2n(n) - K["rms_k"]
        S = (xc * xc).sum(-1)
        mk = ((S + (1 << (sh - 1))) >> sh) if K["rms_round"] else (S >> sh)
        mk = torch.clamp(mk & 0xFFFFFFFF, max=(1 << K["rms_w_mac"]) - 1)
        inv = self.rsq_inv(S, n, mk) if (mode == "hw" and K.get("rms_unit") == "rsq") else self.rms_inv[mk][..., None]
        s2 = FW + K["rms_inv_bits"]
        if self.diag is not None:
            ideal = float(1 << s2) * 16.0 / torch.sqrt(S.double() / n).clamp(min=1e-9)
            self.diag.append((self.cur, mk.cpu().numpy().ravel(), (inv[..., 0].double() / ideal).cpu().numpy().ravel()))
        if mode == "inv":
            r = ((x / sc) * inv.to(F32)) / float(1 << s2) / 16.0
            return r * gamma
        ml = re.fullmatch(r"rlnf(\d+)", mode)
        if ml:                                                # probe: ln/exp route with ideal ln and exp, the log-domain value (-0.5 ln mean) rounded to f fractional bits
            f = int(ml.group(1))
            m = S.double().clamp(min=1) / float(n)
            q = torch.floor(0.5 * torch.log(m) * float(1 << f) + 0.5) / float(1 << f)
            inv = torch.floor(float(1 << s2) * 16.0 * torch.exp(-q) + 0.5).clamp(max=4095).to(torch.int64)[..., None]
            fo_, ob_ = K.get("rms_out_frac", 7), K.get("rms_out_bits", 12)
            so = s2 + 4 - fo_
            y = (((xc * inv + (1 << (so - 1))) if K.get("rms_apply_round", True) else (xc * inv)) >> so).clamp(-(1 << (ob_ - 1)), (1 << (ob_ - 1)) - 1)
            return (y.to(F32) * (1.0 / (1 << fo_))) * gamma
        mm = re.fullmatch(r"rsqm(\d+)w(\d+)", mode)
        if mm:                                                # reciprocal-sqrt from the rounded mean mk (what the ln lane sees): leading one and top t mantissa bits of mk
            t, w = int(mm.group(1)), int(mm.group(2))
            i_ = np.arange(1 << t, dtype=np.float64); f_ = 1.0 / np.sqrt(1.0 + (i_ + 0.5) / (1 << t))
            tab = torch.from_numpy(np.stack([np.floor((1 << (w - 1)) * f_ + 0.5), np.floor((1 << (w - 1)) * f_ * math.sqrt(2.0) + 0.5)]).astype(np.int64)).to(mk.device)
            m1 = mk.clamp(min=1)
            k = torch.frexp(m1.double())[1].to(torch.int64) - 1
            i = ((m1 << t) >> k) & ((1 << t) - 1)
            d = -2 - k                                         # inv = 2^(s2+3) / sqrt(mk) = 2^(s2+4) * 2^(d/2) / sqrt(1+f)
            sh = s2 + 4 + (d >> 1) - (w - 1)
            v = tab[d & 1, i]
            up, dn = sh.clamp(min=0), (-sh).clamp(min=0)
            inv = torch.where(sh >= 0, v << up, (v + (1 << (dn - 1).clamp(min=0))) >> dn).clamp(max=4095)[..., None]
            so = s2 + 4 - 7
            y = ((xc * inv + (1 << (so - 1))) >> so).clamp(-2048, 2047)
            return (y.to(F32) * (1.0 / 128)) * gamma
        mw = re.fullmatch(r"rsq(\d+)b(\d+)(p?)(?:t(\d+))?(?:w(\d+))?", mode)
        if mode.endswith("rsq") or mw:                        # LOD + 256-entry mantissa table + 2^(-k/2) factor (dedicated reciprocal-sqrt unit)
            fo, ob = ({"hwrsq": (4, 8), "hwf3rsq": (3, 8)}[mode]) if not mw else (int(mw.group(1)), int(mw.group(2)))
            lim = 1 << (ob - 1)
            tm, tw = (int(mw.group(4) or 8), int(mw.group(5) or 16)) if mw else (8, 16)       # table index bits, entry bits
            Sd = S.double().clamp(min=1)
            kk = torch.frexp(Sd)[1].to(torch.int64) - 1                                    # leading one of the sum of squares
            idx = torch.floor((Sd / torch.pow(torch.full_like(Sd, 2.0), kk.double()) - 1.0) * float(1 << tm)).clamp(0, (1 << tm) - 1)
            tab = torch.round(float(1 << tw) / torch.sqrt(1.0 + (idx + 0.5) / float(1 << tm))) / float(1 << tw)   # mid-bucket 1/sqrt(1+s), 16-bit entries
            if mw and mw.group(3):                                                          # p: parity (of log2 n - k) folded into the table, one shift, one rounding;
                ln2 = rms_log2n(n)                                              # entries carry one integer bit (value < 2): tw bits = 1 + (tw - 1) fractional
                d = ln2 - kk
                par = (d & 1).to(torch.bool)
                e2 = torch.div(d, 2, rounding_mode="floor")
                fr = 1.0 / torch.sqrt(1.0 + (idx + 0.5) / float(1 << tm))
                tabp = torch.round(float(1 << (tw - 1)) * fr * torch.where(par, torch.full_like(fr, math.sqrt(2.0)), torch.ones_like(fr))) / float(1 << (tw - 1))
                inv = torch.round(float(1 << s2) * 16.0 * torch.pow(torch.full_like(Sd, 2.0), e2.double()) * tabp).clamp(max=4095).to(torch.int64)[..., None]
                so = s2 + 4 - fo
                y = ((xc * inv + (1 << (so - 1))) >> so).clamp(-lim, lim - 1)
                return (y.to(F32) * (1.0 / (1 << fo))) * gamma
            odd = (kk & 1).to(torch.bool)
            ex = torch.pow(torch.full_like(Sd, 2.0), -(kk >> 1).double()) * torch.where(odd, torch.full_like(Sd, round(0.70710678 * 65536) / 65536.0), torch.ones_like(Sd))
            inv = torch.round(float(1 << s2) * 16.0 * math.sqrt(n) * ex * tab).clamp(max=4095).to(torch.int64)[..., None]
            so = s2 + 4 - fo
            y = ((xc * inv + (1 << (so - 1))) >> so).clamp(-lim, lim - 1)
            return (y.to(F32) * (1.0 / (1 << fo))) * gamma
        if mode.endswith("x"):                                # probe: perfect inverse-rms register, same code range and resolution
            fo = {"hwx": 4, "hwf3x": 3}[mode]
            ideal = float(1 << s2) * 16.0 / torch.sqrt(S.double() / n).clamp(min=1e-9)
            y = torch.floor(xc.double() * ideal[..., None] / float(1 << (s2 + 4 - fo)) + 0.5).clamp(-128, 127).to(torch.int64)
            return (y.to(F32) * (1.0 / (1 << fo))) * gamma
        y, xs = self._rms_out(xc, inv, mode)
        return (y.to(F32) * xs) * gamma

    def rsq_inv(self, S, n, mk=None):
        """vpu_ops.rsq_inv / rsq_inv_mk for a tensor of sums of squares S (or rounded means mk when the knobs say rsq_src = 'mk'); int64 [..., 1]."""
        K = self.knobs
        t, w = K["rsq_t"], K["rsq_w"]
        if K.get("rsq_src", "sum") == "mk":
            x = mk.clamp(min=1)
            k = torch.frexp(x.double())[1].to(torch.int64) - 1
            d = -(FW - K["rms_k"]) - k
        else:
            x = S.clamp(min=1)
            k = torch.frexp(x.double())[1].to(torch.int64) - 1                        # leading-one position (S < 2^53: exact)
            d = rms_log2n(n) - k
        i = ((x << t) >> k) & ((1 << t) - 1)
        sh = FW + K["rms_inv_bits"] + 4 + (d >> 1) - (w - 1)
        v = self.rsq_tab[d & 1, i]
        up, dn = sh.clamp(min=0), (-sh).clamp(min=0)
        inv = torch.where(sh >= 0, v << up, (v + (1 << (dn - 1).clamp(min=0))) >> dn)
        return (inv.clamp(max=K["rms_inv_cap"]) if K["rms_inv_cap"] else inv)[..., None]

    def _rms_out(self, xc, inv, mode):
        """int8 output codes and their float32 scale (..., 1) from the int8 input codes and the inverse-rms register."""
        K = self.knobs
        s2 = FW + K["rms_inv_bits"]
        if mode == "hwdyn":                                   # output shift follows the row's inverse rms: no fixed +-8 clip
            sr = torch.frexp(inv.double())[1].to(torch.int64).clamp(min=1)
            y = ((xc * inv + (1 << (sr - 1))) >> sr).clamp(-128, 127)
            return y, torch.pow(torch.full_like(sr, 2.0, dtype=F32), sr.to(F32)) / float(256 * (1 << K["rms_inv_bits"]))
        fo = {"hw": K.get("rms_out_frac", 4), "hwf3": 3, "hwf2": 2}[mode]   # fractional bits of the output code (4: Q4.4, range +-8)
        lim = 1 << (K.get("rms_out_bits", 8) - 1) if mode == "hw" else 128
        so = s2 + 4 - fo
        y = (((xc * inv + (1 << (so - 1))) if K.get("rms_apply_round", True) else (xc * inv)) >> so).clamp(-lim, lim - 1)
        return y, torch.full(y.shape[:-1] + (1,), 1.0 / (1 << fo), dtype=F32, device=y.device)

    def rms_codes(self, x, mode):
        """Normalization without gamma, for gamma folded into the next weights: (int8 codes, row scale) for hardware modes,
        a float tensor for exact."""
        K = self.knobs
        if mode == "exact":
            x64 = x.double()
            return (x64 / torch.sqrt((x64 * x64).mean(-1, keepdim=True) + 1e-5)).to(F32)
        xc, _ = quant_dyn(x)
        n = x.shape[-1]
        sh = FW + rms_log2n(n) - K["rms_k"]
        S = (xc * xc).sum(-1)
        mk = ((S + (1 << (sh - 1))) >> sh) if K["rms_round"] else (S >> sh)
        mk = torch.clamp(mk & 0xFFFFFFFF, max=(1 << K["rms_w_mac"]) - 1)
        inv = self.rsq_inv(S, n, mk) if (mode == "hw" and K.get("rms_unit") == "rsq") else self.rms_inv[mk][..., None]
        y, xs = self._rms_out(xc, inv, mode)
        c = rms_corr(n)
        return (y, xs) if c == 1.0 else (y, xs * torch.tensor(c, dtype=F32, device=xs.device))

    def fold_gamma(self):
        """Per layer: int8 weights and row scales of wq/wk/wv with ln1 and of wg/wu with ln2 folded in (requantized per output row)."""
        for ly in self.layers:
            if "wq_f" in ly:
                continue
            for names, g in ((("q", "k", "v"), ly["ln1"]), (("g", "u"), ly["ln2"])):
                for nm in names:
                    wf = ly["w" + nm].to(F32) * ly["s" + nm][:, None] * g[None, :]
                    sc = wf.abs().amax(-1) / torch.full_like(ly["s" + nm], 127.0)
                    ly["w" + nm + "_f"] = round_away(wf / sc[:, None]).clamp(-128, 127).to(torch.int8)
                    ly["s" + nm + "_f"] = sc

    def lin_any(self, inp, ly, nm, folded):
        W, sc = (ly["w" + nm + "_f"], ly["s" + nm + "_f"]) if folded else (ly["w" + nm], ly["s" + nm])
        return self.linear_q(inp[0], inp[1], W, sc) if isinstance(inp, tuple) else self.linear(inp, W, sc)

    def sigma_variant(self, v):
        """(table int64 [256] indexed by gate code + 128, fractional bits) for the sigmoid-table variants of the SwiGLU chain:
        id<fw> correctly rounded; sym<fw> half table (negative codes use 2^fw - table[-code]); d<k> 2^(8-k) entries (low k code bits dropped, bucket midpoint);
        rcp<E>_<M> sigmoid from the shared units: exp(-|g|) at E fractional bits, 1/(1+e) from a 2^M-entry mantissa reciprocal table, negative side by symmetry."""
        key = ("sig", v)
        if key in self.cache:
            return self.cache[key]
        g = np.arange(-128, 128, dtype=np.float64)
        sg = lambda x: 1.0 / (1.0 + np.exp(-x))
        fw = self.knobs["sw_frac_w"]
        if m := re.fullmatch(r"(id|sym)(\d+)", v):
            fw = int(m.group(2))
            tab = np.round((1 << fw) * sg(g / 16.0))
            if m.group(1) == "sym":
                pos = np.round((1 << fw) * sg(np.abs(g) / 16.0))
                tab = np.where(g >= 0, pos, (1 << fw) - pos)
        elif m := re.fullmatch(r"d(\d+)", v):
            k = int(m.group(1))
            mid = np.floor(g / (1 << k)) * (1 << k) + ((1 << k) - 1) / 2.0
            tab = np.round((1 << fw) * sg(mid / 16.0))
        elif m := re.fullmatch(r"sd(\d+)(c?)", v):                 # symmetric and bucketed: 2^(7-k) entries for the non-negative codes
            k = int(m.group(1))
            a = np.abs(g)
            pos = np.round((1 << fw) * sg((np.floor(a / (1 << k)) * (1 << k) + ((1 << k) - 1) / 2.0) / 16.0))
            tab = np.where(g >= 0, pos, (1 << fw) - pos)
            if m.group(2):                                          # c: entries kept in 1..2^fw-1 (6 bits unsigned, as sigma_rom stores them)
                tab = tab.clip(1, (1 << fw) - 1)
        elif m := re.fullmatch(r"rcp(\d+)_(\d+)", v):
            E, M = int(m.group(1)), int(m.group(2))
            e = np.round((1 << E) * np.exp(-np.abs(g) / 16.0)) / (1 << E)
            idx = np.floor(e * (1 << M)).clip(0, (1 << M) - 1)                 # 1+e in [1,2]: mantissa e
            pos = np.round((1 << fw) / (1.0 + (idx + 0.5) / (1 << M)))
            tab = np.where(g >= 0, pos, (1 << fw) - pos)
        else:
            raise ValueError(v)
        out = (torch.from_numpy(tab.astype(np.int64)).to(self.dev), fw)
        self.cache[key] = out
        return out

    def swiglu(self, gate, up, mode):
        """mode: exact | hw | and single-effect probes of the hardware path (everything else exact):
        gclip (gate clipped to Q4.4 range), ground (gate rounded to 1/16), gq (both), gsig (gq + sigma table), gsc (gsig + 12-bit scratch),
        uq (8-bit up code), oq (8-bit output with the dynamic power-of-two row gain); hwdirect = hw with the int8 output fed to the down projection as is."""
        K = self.knobs
        fw = K["sw_frac_w"]
        sigma = self.sigma
        if "@" in mode:                                        # sigmoid-table variant, e.g. hw@sym6
            mode, v = mode.split("@")
            sigma, fw = self.sigma_variant(v)
        silu = lambda g: g / (1.0 + torch.exp(-g))
        if mode == "exact":
            return silu(gate) * up
        if mode == "gclip":
            return silu(gate.clamp(-8.0, 127.0 / 16.0)) * up
        if mode == "ground":
            return silu(round_away(gate * 16.0).to(F32) / 16.0) * up
        if mode == "gq":
            return silu(round_away(gate * 16.0).clamp(-128, 127).to(F32) / 16.0) * up
        if mode == "uq":
            u8, us = quant_dyn(up)
            return silu(gate) * (u8.to(F32) * us)
        if mode == "oqx":                                   # probe: int8 output with the exact row scale max/127 instead of a power-of-two gain
            m = up.abs().amax(-1, keepdim=True)
            us = torch.where(m > 0, m / torch.full_like(m, 127.0), torch.ones_like(m)).double()
            pc = (silu(gate) * up).double() / us
            sc = 127.0 / pc.abs().amax(-1, keepdim=True).clamp(min=1e-30)
            y = torch.floor(pc * sc + 0.5).clamp(-128, 127)
            return (y / sc * us).to(F32)
        if mode == "oq":
            m = up.abs().amax(-1, keepdim=True)
            us = torch.where(m > 0, m / torch.full_like(m, 127.0), torch.ones_like(m)).double()     # unit of the up code
            pc = (silu(gate) * up).double() / us                                                     # product in up-code units
            mx = pc.abs().amax(-1, keepdim=True).clamp(min=1e-30)
            e = torch.floor(torch.log2(torch.full_like(mx, 127.0) / mx)).clamp(-8, K["sw_gain_max"])
            sc = torch.pow(torch.full_like(mx, 2.0), e)
            y = torch.floor(pc * sc + 0.5).clamp(-128, 127)
            return (y / sc * us).to(F32)
        g8 = round_away(gate * 16.0).clamp(-128, 127)
        w = g8 * sigma[g8 + 128]
        n = K["sw_scratch_bits"]
        drop = 8 + fw - n if (n is not None and n < 8 + fw) else 0
        if mode in ("gsig", "gsc"):
            if mode == "gsc" and drop:
                w = ((((w + (1 << (drop - 1))) if K.get("sw_silu_round", True) else w) >> drop).clamp(-(1 << (n - 1)), (1 << (n - 1)) - 1)) << drop
            return (w.to(F32) / float(1 << (fw + 4))) * up
        u8, us = quant_dyn(up)
        if drop:
            lim = 1 << (n - 1)
            prod = (((w + (1 << (drop - 1))) if K.get("sw_silu_round", True) else w) >> drop).clamp(-lim, lim - 1) * u8 << drop
        else:
            prod = w * u8
        total = fw + 4
        top = (1 << (K.get("sw_out_bits", 8) - 1)) - 1 if mode in ("hw", "hwdirect") else 127
        mx = prod.abs().amax(-1, keepdim=True).clamp(min=1).double()
        e = torch.floor(torch.log2(torch.full_like(mx, float(top) * float(1 << total)) / mx)).to(torch.int64).clamp(-8, K["sw_gain_max"])
        if mode in ("hw", "hwdirect"):
            if self.rec_e is not None:
                self.rec_e[self.cur[0]].append(e.flatten().cpu())
            if self.se is not None:                                # static gain: one exponent per layer instead of the row's own
                e = torch.full_like(e, int(self.se[self.cur[0]]))
        sh = total - e
        rnd = (1 << (sh - 1).clamp(min=0)) if K.get("sw_apply_round", True) else torch.zeros_like(sh)
        y = torch.where(sh > 0, (prod + rnd) >> sh.clamp(min=0), prod << (-sh).clamp(min=0)).clamp(-top - 1, top)
        scale = us * torch.pow(torch.tensor(2.0, dtype=F32, device=gate.device), -e.to(F32))
        mo = re.fullmatch(r"hw(\d+)", mode)
        if mo:                                                 # wider SwiGLU output code, dequantized to float: the next linear requantizes it exactly
            ob = int(mo.group(1)); top = (1 << (ob - 1)) - 1
            e2 = torch.floor(torch.log2(torch.full_like(mx, float(top) * float(1 << total)) / mx)).to(torch.int64).clamp(-8, K["sw_gain_max"])
            sh2 = total - e2
            y2 = torch.where(sh2 > 0, (prod + (1 << (sh2 - 1).clamp(min=0))) >> sh2.clamp(min=0), prod << (-sh2).clamp(min=0)).clamp(-top - 1, top)
            return (y2.to(F32) * us) * torch.pow(torch.tensor(2.0, dtype=F32, device=gate.device), -e2.to(F32))
        if mode == "hwx":                                      # exact row scale (a multiplier instead of the power-of-two shift), codes go straight to the down projection
            sc = 127.0 / prod.abs().amax(-1, keepdim=True).clamp(min=1).double()
            yx = torch.floor(prod.double() * sc + 0.5).clamp(-128, 127).to(torch.int64)
            return yx, (us.double() / (sc * float(1 << total))).to(F32)
        if mode == "hwdirect":
            return y, scale                                    # int8 codes and their row scale go straight to the down projection
        return (y.to(F32) * us) * torch.pow(torch.tensor(2.0, dtype=F32, device=gate.device), -e.to(F32))

    @staticmethod
    def rope(x, cos, sin):
        d = x.shape[-1] // 2
        rot = torch.cat([-x[..., d:], x[..., :d]], dim=-1)
        return (x * cos[None, :, None, :]) + (rot * sin[None, :, None, :])

    def ln_q12(self, s):
        L = torch.frexp(s.double())[1].to(torch.int64) - 1            # floor(log2 s), s >= 1
        m = torch.where(L >= 6, (s >> (L - 6).clamp(min=0)) & 63, (s << (6 - L).clamp(min=0)) & 63)
        return (L - 16) * LN2_12 + self.lnm12[m]

    def attention(self, L, q, k, v, mode, chunk=4):
        """q (W,S1,H,D), k,v (W,S1,Hkv,D) float32 after rope for positions 1..N-1; BOS key/value from the image at position 0."""
        W, S1 = q.shape[0], q.shape[1]
        N, H, Hkv, D = S1 + 1, self.H, self.Hkv, self.D
        g = H // Hkv
        ly = self.layers[L]
        outs = []
        for w0 in range(0, W, chunk):
            qq, kk, vv = q[w0:w0 + chunk], k[w0:w0 + chunk], v[w0:w0 + chunk]
            Wc = qq.shape[0]
            if mode == "fp":
                bk = ly["bos_k"].to(F32) * ly["kscale"][:, None]; bv = ly["bos_v"].to(F32) * ly["vscale"][:, None]
                K_ = torch.cat([bk[None, None].expand(Wc, 1, Hkv, D), kk], 1); V_ = torch.cat([bv[None, None].expand(Wc, 1, Hkv, D), vv], 1)
                outs.append(self._attn_float(qq, K_, V_, g))
                continue
            q8 = round_away(qq / ly["qscale"][None, None, :, None]).clamp(-128, 127)
            k8 = round_away(kk / ly["kscale"][None, None, :, None]).clamp(-128, 127)
            v8 = round_away(vv / ly["vscale"][None, None, :, None]).clamp(-128, 127)
            K8 = torch.cat([ly["bos_k"][None, None].expand(Wc, 1, Hkv, D), k8], 1)
            V8 = torch.cat([ly["bos_v"][None, None].expand(Wc, 1, Hkv, D), v8], 1)
            outs.append(self._attn_int(L, q8, K8, V8, mode))
        return torch.cat(outs, 0)

    def _attn_float(self, q, K_, V_, g):
        Wc, S1, H, D = q.shape
        N = S1 + 1
        Kr, Vr = K_.repeat_interleave(g, 2), V_.repeat_interleave(g, 2)
        sc = torch.einsum("wqhd,wkhd->whqk", q, Kr) / math.sqrt(D)
        qi = torch.arange(S1, device=q.device)[:, None]; ki = torch.arange(N, device=q.device)[None, :]
        sc = sc.masked_fill(ki > qi + 1, float("-inf"))
        p = torch.softmax(sc, dim=-1)
        return torch.einsum("whqk,wkhd->wqhd", p, Vr)

    def _attn_int(self, L, q8, K8, V8, mode):
        ly = self.layers[L]
        Wc, S1, H, D = q8.shape
        Hkv, N = self.Hkv, S1 + 1
        g = H // Hkv
        dev = q8.device
        qg = q8.reshape(Wc, S1, Hkv, g, D).to(F32)
        acc = torch.einsum("wqkgd,wskd->wkgqs", qg, K8.to(F32)).round().to(torch.int64)       # exact: |acc| < 2^24
        qi = torch.arange(S1, device=dev)[:, None]; ki = torch.arange(N, device=dev)[None, :]
        valid = (ki <= qi + 1)[None, None, None]                                              # (1,1,1,S1,N)
        big = torch.iinfo(torch.int64).min // 4
        macc = acc.masked_fill(~valid, big).amax(-1, keepdim=True)
        diff = torch.where(valid, acc - macc, torch.zeros_like(acc))
        mult = ly["smult"].reshape(Hkv, g)[None, :, :, None, None]
        code = ((diff * mult + (1 << 19)) >> 20).clamp(-128, 127)
        code = torch.where(valid, code, torch.full_like(code, -128))
        vs = ly["vscale"]
        if mode in ("q8", "qc"):
            if mode == "q8":
                scale = (ly["qscale"].reshape(Hkv, g) * ly["kscale"][:, None] / math.sqrt(D)).double()[None, :, :, None, None]
                xr = diff.double() * scale
            else:
                xr = code.double() / 16.0
            xr = xr.masked_fill(~valid, float("-inf"))
            p = torch.softmax(xr, dim=-1)
            o = torch.einsum("wkgqs,wskd->wqkgd", p, V8.double() * vs.double()[None, None, :, None])
            return o.reshape(Wc, S1, H, D).to(F32)
        # --- 'hw': VPU 8-key tiles + integer log-sum-exp + P.V
        T = (N + 7) // 8
        pad = T * 8 - N
        c = torch.nn.functional.pad(code, (0, pad), value=-128).reshape(Wc, Hkv, g, S1, T, 8)
        vm = torch.nn.functional.pad(valid.expand(Wc, Hkv, g, S1, N), (0, pad), value=False).reshape(Wc, Hkv, g, S1, T, 8)
        mx = c.amax(-1, keepdim=True)
        d = (c - mx).clamp(-128, 127)
        Ssum = self.raw[d + 128].sum(-1)
        q46 = self.knobs.get("sm_z_frac", 4) == 6                                              # model-only variant: Q4.6 ln-to-exp interface
        if q46:                                                                                # (export_tables_sm_q46.py): z and x - z at 6 fractional bits
            ln_s = self.ln16[(Ssum >> 8) & 0xFFFF].clamp(-512, 511)
            z = (4 * mx[..., 0] + ln_s).clamp(-512, 511)
            d2 = (4 * c - z[..., None]).clamp(-512, 511)
            p8 = (self.raw6[d2 + 512] >> 6).clamp(max=255)
        else:
            ln_s = self.ln16[(Ssum >> 8) & 0xFFFF].clamp(-128, 127)
            z = (mx[..., 0] + ln_s).clamp(-128, 127)
            d2 = (c - z[..., None]).clamp(-128, 127)
            p8 = (self.raw[d2 + 128] >> 4).clamp(max=255)
        live = vm.any(-1)
        if self.knobs.get("sm_tile_skip", True):                                               # skip tiles whose valid keys are all clipped at -128
            live = live & ~torch.where(vm, c == -128, torch.ones_like(vm)).all(-1)
        zmax = torch.where(live, z, torch.full_like(z, -100000)).amax(-1, keepdim=True)
        if q46:
            Sc = torch.where(live, self.exp64[(zmax - z).clamp(0, 1023)], torch.zeros_like(z)).sum(-1, keepdim=True).clamp(min=1)
            lse = zmax + ((self.ln_q12(Sc) + 32) >> 6)
            resc = torch.where(live, self.exp64[(lse - z).clamp(0, 1023)], torch.zeros_like(z))
        else:
            Sc = torch.where(live, self.exp16[(zmax - z).clamp(0, 255)], torch.zeros_like(z)).sum(-1, keepdim=True).clamp(min=1)
            lse = zmax + ((self.ln_q12(Sc) + 128) >> 8)
            resc = torch.where(live, self.exp16[(lse - z).clamp(0, 255)], torch.zeros_like(z))
        pw = torch.where(vm & live[..., None], p8 * resc[..., None], torch.zeros_like(p8))
        pw = pw.reshape(Wc, Hkv, g, S1, T * 8)[..., :N].double()
        y = torch.einsum("wkgqs,wskd->wqkgd", pw, V8.double())                                 # exact: < 2^53
        y = (y.to(torch.int64) + (1 << 15)) >> 16
        o = y.to(torch.int32).to(F32) * (vs / torch.full_like(vs, 255.0))[None, None, :, None, None]
        return o.reshape(Wc, S1, H, D)

    # ------------------------------------------------------------------ model
    def embed(self, ids):
        bits = self.embed_bits[ids.cpu().long()]
        return (bits.to(torch.int32) << 16).view(torch.float32).to(self.dev)

    def apply_variant(self, ops):
        """Select the table knobs, softmax ln table and static SwiGLU gain of a variant (Ops.ko / .tbl / .se); the plain Ops leave the model as built."""
        self.knobs = {**self.base_knobs, **dict(ops.ko)}
        self.ln16 = self.alt_ln16[ops.tbl] if ops.tbl else self.ln16_base
        self.se = self.static_e[ops.se] if ops.se else None

    def hidden_states(self, ids, ops, log=None):
        """ids: (W,N) int64 windows (position 0 = BOS). Returns float32 hidden states of positions 1..N-1 after the last layer."""
        self.apply_variant(ops)
        W, N = ids.shape
        x = self.embed(ids[:, 1:])
        cos, sin = self.cos[1:N], self.sin[1:N]
        for L in range(self.nl):
            with self._resident(L):
                x = self._layer(L, self.layers[L], x, cos, sin, ops)
            if log:
                log(L)
        return x

    @contextlib.contextmanager
    def _resident(self, L):
        """The weights of layer L on the device for the duration of the block (a no-op unless streaming)."""
        if not self.stream:
            yield; return
        cpu = self.layers[L]
        self.layers[L] = {k: v.to(self.dev) for k, v in cpu.items()}
        try:
            yield
        finally:
            self.layers[L] = cpu

    def _layer(self, L, ly, x, cos, sin, ops):
        """One transformer layer on the hidden states x (W, N-1, hidden) of positions 1..N-1; BOS K/V come from the image."""
        W, S1 = x.shape[0], x.shape[1]
        N = S1 + 1
        H, Hkv, D = self.H, self.Hkv, self.D
        self.cur = (L, "ln1")
        m1, m2 = ops.rms_mode(L, "ln1"), ops.rms_mode(L, "ln2")
        f1, f2 = m1.endswith("fold"), m2.endswith("fold")
        if f1 or f2:
            self.fold_gamma()
        xn = self.rms_codes(x, m1[:-4]) if f1 else self.rms(x, ly["ln1"], m1)
        q = self.lin_any(xn, ly, "q", f1).reshape(W, N - 1, H, D)
        k = self.lin_any(xn, ly, "k", f1).reshape(W, N - 1, Hkv, D)
        v = self.lin_any(xn, ly, "v", f1).reshape(W, N - 1, Hkv, D)
        q, k = self.rope(q, cos, sin), self.rope(k, cos, sin)
        if self.cap is not None:
            c = self.cap.setdefault(L, [torch.zeros(n, device=x.device, dtype=F32) for n in (H, Hkv, Hkv)])
            for i, a_ in enumerate((q, k, v)):
                c[i] = torch.maximum(c[i], a_.abs().amax(dim=(0, 1, 3)))
        a = self.attention(L, q, k, v, ops.attn)
        x1 = x + self.linear(a.reshape(W, N - 1, -1), ly["wo"], ly["so"])
        self.cur = (L, "ln2")
        xn2 = self.rms_codes(x1, m2[:-4]) if f2 else self.rms(x1, ly["ln2"], m2)
        gate = self.lin_any(xn2, ly, "g", f2); up = self.lin_any(xn2, ly, "u", f2)
        f = self.swiglu(gate, up, ops.sw_mode(L))
        return x1 + (self.linear_q(f[0], f[1], ly["wd"], ly["sd"]) if isinstance(f, tuple) else self.linear(f, ly["wd"], ly["sd"]))

    def bos_kv(self, bos_id):
        """Float K and V (layers, Hkv, D) of the context-free BOS token at position 0 through the exact W8A8 dataflow (one key: softmax = 1, attention output = V)."""
        ops = Ops("exact", "exact", "fp")
        self.apply_variant(ops)
        x = self.embed(torch.tensor([[bos_id]]))
        cos0, sin0 = self.cos[0:1], self.sin[0:1]
        g = self.H // self.Hkv
        ks, vs = [], []
        for L in range(self.nl):
            with self._resident(L):
                ly = self.layers[L]
                self.cur = (L, "ln1")
                xn = self.rms(x, ly["ln1"], "exact")
                k = self.rope(self.linear(xn, ly["wk"], ly["sk"]).reshape(1, 1, self.Hkv, self.D), cos0, sin0)
                v = self.linear(xn, ly["wv"], ly["sv"]).reshape(1, 1, self.Hkv, self.D)
                ks.append(k[0, 0].cpu()); vs.append(v[0, 0].cpu())
                a = v.repeat_interleave(g, 2)
                x1 = x + self.linear(a.reshape(1, 1, -1), ly["wo"], ly["so"])
                self.cur = (L, "ln2")
                xn2 = self.rms(x1, ly["ln2"], "exact")
                f = self.swiglu(self.linear(xn2, ly["wg"], ly["sg"]), self.linear(xn2, ly["wu"], ly["su"]), "exact")
                x = x1 + self.linear(f, ly["wd"], ly["sd"])
        return torch.stack(ks).numpy(), torch.stack(vs).numpy()

    def logits(self, x, ops):
        xn = self.rms(x, self.final_norm, ops.rms_mode(None, "final"))
        x8, xs = quant_dyn(xn)
        acc = self.imm(x8.reshape(-1, x8.shape[-1]), self.lm_w).to(torch.int32).to(F32)
        return (acc * xs.reshape(-1, 1)) * self.lm_s

    def nll_all(self, ids, ops, batch=6, log=None, rows=1024, vchunk=32768, head=True):
        """nll [W, N-2] of all windows. Without streaming: nll over batches of windows. With streaming: layer-major, each layer's weights go to the device once
        per call and every window batch passes through it; the LM head is applied in vocabulary blocks (the logsumexp is combined across blocks)."""
        if not self.stream:
            if not head:
                for w in range(0, len(ids), batch):
                    self.hidden_states(ids[w:w + batch], ops, log)
                return None
            return np.concatenate([self.nll(ids[w:w + batch], ops, log, rows) for w in range(0, len(ids), batch)])
        self.apply_variant(ops)
        W, N = ids.shape
        x = torch.cat([self.embed(ids[w:w + batch, 1:]) for w in range(0, W, batch)])
        cos, sin = self.cos[1:N], self.sin[1:N]
        for L in range(self.nl):
            with self._resident(L):
                for w in range(0, W, batch):
                    x[w:w + batch] = self._layer(L, self.layers[L], x[w:w + batch], cos, sin, ops)
            if log:
                log(L)
        if not head:
            return None
        flat = x[:, :N - 2].reshape(-1, x.shape[-1])
        R = flat.shape[0]
        tgt = ids[:, 2:N].reshape(-1).to(self.dev)
        self.cur = (None, "final")
        codes, scl = [], []
        for i in range(0, R, 4096):
            c, sc = quant_dyn(self.rms(flat[i:i + 4096], self.final_norm, ops.rms_mode(None, "final")))
            codes.append(c.to(torch.int8)); scl.append(sc)
        codes, scl = torch.cat(codes), torch.cat(scl)
        lse = torch.full((R,), float("-inf"), dtype=torch.float64, device=self.dev)
        tl = torch.zeros(R, dtype=torch.float64, device=self.dev)
        V = self.lm_w.shape[0]
        for v0 in range(0, V, vchunk):
            Wc, wsc = self.lm_w[v0:v0 + vchunk].to(self.dev), self.lm_s[v0:v0 + vchunk].to(self.dev)
            for i in range(0, R, rows):
                lg = ((self.imm(codes[i:i + rows].to(torch.int64), Wc).to(torch.int32).to(F32) * scl[i:i + rows]) * wsc).double()
                lse[i:i + rows] = torch.logaddexp(lse[i:i + rows], torch.logsumexp(lg, dim=-1))
                t = tgt[i:i + rows]
                hit = (t >= v0) & (t < v0 + Wc.shape[0])
                tl[i:i + rows] += torch.where(hit, lg.gather(1, (t - v0).clamp(0, Wc.shape[0] - 1)[:, None])[:, 0], torch.zeros_like(lse[i:i + rows]))
        return (lse - tl).reshape(W, N - 2).cpu().numpy()

    def nll(self, ids, ops, log=None, rows=1024):
        """Negative log-likelihood [W, N-2] of tokens 2..N-1 (the token after BOS is not scored, like llama_host --ppl)."""
        W, N = ids.shape
        x = self.hidden_states(ids, ops, log)[:, :N - 2]
        tgt = ids[:, 2:N].reshape(-1).to(self.dev)
        flat = x.reshape(-1, x.shape[-1])
        self.cur = (None, "final")
        xn = self.rms(flat, self.final_norm, ops.rms_mode(None, "final"))
        out = torch.empty(flat.shape[0], dtype=torch.float64, device=self.dev)
        for i in range(0, flat.shape[0], rows):
            x8, xs = quant_dyn(xn[i:i + rows])
            lg = ((self.imm(x8, self.lm_w).to(torch.int32).to(F32) * xs) * self.lm_s).double()
            out[i:i + rows] = torch.logsumexp(lg, dim=-1) - lg.gather(1, tgt[i:i + rows, None])[:, 0]
        return out.reshape(W, N - 2).cpu().numpy()
