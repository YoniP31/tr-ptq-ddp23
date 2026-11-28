#!/usr/bin/env python3
"""Cost of two firmware workarounds of the frozen design (vpu_ops.HW, tables_hw.npz), Llama-3.2-1B, model only (fw_torch.py is not modified).

a) BOS: the firmware takes the K/V of the BOS token (position 0) from the model image, computed through the exact float RMSNorm (EXACT_TOKEN_IDS in
   tools/models/llama32_1b.py, Model.bos_kv here). Variant: the same context-free BOS pass with the hardware RMSNorm at ln1 and ln2 (everything else as
   in bos_kv: exact SwiGLU, single-key attention = V), quantized with the image's k / v scales like the image entries (round half away, clip to int8).
   A second variant also runs the BOS's SwiGLU on the hardware model.
b) Gate clip: the SwiGLU gate enters the VPU as an int8 Q4.4 code (SWIGLU_Q44_SCALE = 1/16), so |gate| > 127/16 = 7.94 saturates. Counted per layer on
   all scored positions (1..255) of the windows during the frozen whole-path run. Variant "gate wide": the same Q4.4 resolution with a 12-bit code
   (range +-128), the sigma table saturated outside its 256 codes (sigma(x >= 7.94) = last entry, sigma(x < -8) = first entry) and the silu scratch
   widened by the same 4 bits; everything else frozen.

Every variant is the whole path (RMSNorm, SwiGLU and integer attention on the hardware model) and is compared per window with the frozen whole path of the
same run (paired standard error over windows), and with R0 (the all-exact dataflow).
Usage: fw_workarounds.py <fw_dir> <tables_hw.npz> <windows_300.npy> <out_dir> [device] [n] [batch]
"""
import json
import os
import sys

import numpy as np
import torch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "models"))
import fw_torch as T  # noqa: E402

F32 = torch.float32


class Model(T.Model):
    gstat = None                      # per layer: [elements, code > 127, code < -128]

    def bos_kv_modes(self, bos_id, rms_mode="exact", sw_mode="exact"):
        """Model.bos_kv with the RMSNorm (and optionally SwiGLU) of the BOS pass switched to another mode."""
        self.apply_variant(T.Ops("exact", "exact", "fp"))
        x = self.embed(torch.tensor([[bos_id]]))
        cos0, sin0 = self.cos[0:1], self.sin[0:1]
        g = self.H // self.Hkv
        ks, vs = [], []
        for L in range(self.nl):
            with self._resident(L):
                ly = self.layers[L]
                self.cur = (L, "ln1")
                xn = self.rms(x, ly["ln1"], rms_mode)
                k = self.rope(self.linear(xn, ly["wk"], ly["sk"]).reshape(1, 1, self.Hkv, self.D), cos0, sin0)
                v = self.linear(xn, ly["wv"], ly["sv"]).reshape(1, 1, self.Hkv, self.D)
                ks.append(k[0, 0].cpu()); vs.append(v[0, 0].cpu())
                a = v.repeat_interleave(g, 2)
                x1 = x + self.linear(a.reshape(1, 1, -1), ly["wo"], ly["so"])
                self.cur = (L, "ln2")
                xn2 = self.rms(x1, ly["ln2"], rms_mode)
                f = self.swiglu(self.linear(xn2, ly["wg"], ly["sg"]), self.linear(xn2, ly["wu"], ly["su"]), sw_mode)
                x = x1 + self.linear(f, ly["wd"], ly["sd"])
        self.cur = None
        return torch.stack(ks).numpy(), torch.stack(vs).numpy()

    def swiglu(self, gate, up, mode):
        if mode == "hw" and self.gstat is not None and self.cur is not None and self.cur[0] is not None:
            r = T.round_away(gate * 16.0)
            s = self.gstat.setdefault(self.cur[0], [0, 0, 0])
            s[0] += r.numel(); s[1] += int((r > 127).sum()); s[2] += int((r < -128).sum())
        if mode != "hw_gw":
            return super().swiglu(gate, up, mode)
        # gate wide: 12-bit Q4.4-resolution gate code, saturated sigma, silu scratch 4 bits wider; otherwise the frozen hw branch of fw_torch.swiglu
        K = self.knobs
        fw = K["sw_frac_w"]
        gw = T.round_away(gate * 16.0).clamp(-2048, 2047)
        w = gw * self.sigma[gw.clamp(-128, 127) + 128]
        n = K["sw_scratch_bits"] + 4
        drop = 8 + fw - (n - 4) if (n - 4) < 8 + fw else 0
        u8, us = T.quant_dyn(up)
        if drop:
            lim = 1 << (n - 1)
            prod = (((w + (1 << (drop - 1))) if K.get("sw_silu_round", True) else w) >> drop).clamp(-lim, lim - 1) * u8 << drop
        else:
            prod = w * u8
        total = fw + 4
        top = (1 << (K.get("sw_out_bits", 8) - 1)) - 1
        mx = prod.abs().amax(-1, keepdim=True).clamp(min=1).double()
        e = torch.floor(torch.log2(torch.full_like(mx, float(top) * float(1 << total)) / mx)).to(torch.int64).clamp(-8, K["sw_gain_max"])
        sh = total - e
        rnd = (1 << (sh - 1).clamp(min=0)) if K.get("sw_apply_round", True) else torch.zeros_like(sh)
        y = torch.where(sh > 0, (prod + rnd) >> sh.clamp(min=0), prod << (-sh).clamp(min=0)).clamp(-top - 1, top)
        return (y.to(F32) * us) * torch.pow(torch.tensor(2.0, dtype=F32, device=gate.device), -e.to(F32))


def ra(x):
    return np.trunc(np.where(x >= 0, x + 0.5, x - 0.5))


def stat(x, ref):
    dw = x.mean(1) - ref.mean(1)
    return 100 * (np.exp(x.mean() - ref.mean()) - 1), 100 * dw.std(ddof=1) / np.sqrt(len(dw))


def main():
    fw, tb, wf, out = sys.argv[1:5]
    dev = sys.argv[5] if len(sys.argv) > 5 else "cuda"
    n = int(sys.argv[6]) if len(sys.argv) > 6 else 300
    batch = int(sys.argv[7]) if len(sys.argv) > 7 else 6
    os.makedirs(out, exist_ok=True)
    torch.set_grad_enabled(False)
    win = torch.from_numpy(np.load(wf).astype(np.int64)[:n]).to(dev)
    m = Model(fw, tb, dev)
    bos = int(win[0, 0])
    img_k = [m.layers[L]["bos_k"].clone() for L in range(m.nl)]
    img_v = [m.layers[L]["bos_v"].clone() for L in range(m.nl)]
    ksc = np.stack([m.layers[L]["kscale"].cpu().numpy() for L in range(m.nl)]); vsc = np.stack([m.layers[L]["vscale"].cpu().numpy() for L in range(m.nl)])

    def codes(kf, vf):
        return np.clip(ra(kf / ksc[:, :, None]), -128, 127).astype(np.int64), np.clip(ra(vf / vsc[:, :, None]), -128, 127).astype(np.int64)

    ke, ve = codes(*m.bos_kv_modes(bos, "exact", "exact"))
    kh, vh = codes(*m.bos_kv_modes(bos, "hw", "exact"))
    kh2, vh2 = codes(*m.bos_kv_modes(bos, "hw", "hw"))
    imk, imv = np.stack([t.cpu().numpy() for t in img_k]), np.stack([t.cpu().numpy() for t in img_v])
    info = {"bos_id": bos,
            "image_vs_exact_recomputed": {"k_codes_differ": int((imk != ke).sum()), "v_codes_differ": int((imv != ve).sum()), "of": int(imk.size)},
            "hw_rms_vs_image": {"k_codes_differ": int((kh != imk).sum()), "v_codes_differ": int((vh != imv).sum()),
                                "k_max_abs_diff": int(np.abs(kh - imk).max()), "v_max_abs_diff": int(np.abs(vh - imv).max()),
                                "k_codes_saturated": int((np.abs(kh) >= 127).sum()), "v_codes_saturated": int((np.abs(vh) >= 127).sum())},
            "hw_rms_sw_vs_image": {"k_codes_differ": int((kh2 != imk).sum()), "v_codes_differ": int((vh2 != imv).sum())}}
    print(json.dumps(info), flush=True)

    def set_bos(k, v):
        for L in range(m.nl):
            m.layers[L]["bos_k"] = torch.as_tensor(k[L]).to(img_k[L].device)
            m.layers[L]["bos_v"] = torch.as_tensor(v[L]).to(img_v[L].device)

    res = {}
    whole = T.Ops("hw", "hw", "hw")
    res["R0"] = np.asarray(m.nll_all(win, T.Ops("exact", "exact", "fp"), batch))
    m.gstat = {}
    res["frozen"] = np.asarray(m.nll_all(win, whole, batch))
    gst, m.gstat = m.gstat, None
    set_bos(kh, vh)
    res["bos_hw_rms"] = np.asarray(m.nll_all(win, whole, batch))
    set_bos(kh2, vh2)
    res["bos_hw_rms_swiglu"] = np.asarray(m.nll_all(win, whole, batch))
    set_bos(imk, imv)
    import dataclasses
    res["gate_wide"] = np.asarray(m.nll_all(win, dataclasses.replace(whole, swiglu="hw_gw"), batch))
    for k, v in res.items():
        np.save(os.path.join(out, f"nll_{k}.npy"), v)

    L_ = sorted(gst)
    tot = np.array([gst[L] for L in L_], dtype=np.int64)
    gate = {"per_layer": {int(L): {"elements": int(a), "above_7.94": int(b), "below_-8": int(c), "fraction": (b + c) / a} for L, (a, b, c) in zip(L_, tot)},
            "overall": {"elements": int(tot[:, 0].sum()), "clipped": int(tot[:, 1:].sum()), "fraction": float(tot[:, 1:].sum() / tot[:, 0].sum())}}
    summ = {"windows": int(win.shape[0]), "scored_tokens": int(res["R0"].size), "R0_ppl": float(np.exp(res["R0"].mean())), "bos": info, "gate_clip": gate, "rows": {}}
    for k, v in res.items():
        r0, se0 = stat(v, res["R0"])
        df, sed = stat(v, res["frozen"])
        summ["rows"][k] = {"ppl": float(np.exp(v.mean())), "vs_R0_pct": r0, "vs_R0_se": se0, "vs_frozen_pct": df, "vs_frozen_se": sed,
                           "significant_vs_frozen": bool(abs(df) > 2 * sed) if k not in ("frozen", "R0") else None}
    json.dump(summ, open(os.path.join(out, "summary.json"), "w"), indent=1)
    print(json.dumps(summ["rows"], indent=1))
    print("gate clip overall:", gate["overall"])


if __name__ == "__main__":
    main()
