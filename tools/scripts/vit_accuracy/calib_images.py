"""
tools/scripts/vit_accuracy/calib_images.py — deterministic synthetic calibration
image set (no external dataset / network access required).

There are no real photos in this repo (and it would not be appropriate to
substitute another user's personal files), so this generates a diverse set of
224x224x3 uint8 images — gradients, checkerboards at several frequencies,
colored blobs/edges, and structured + uniform noise — spanning a range of
spatial-frequency and contrast statistics. This is consistent with (and more
diverse than) calibrate_vit_tiny.py's own calibration data, which uses uniform
random noise images.

Used by eval_calibration.py to measure quantization accuracy without needing a
real dataset. For final validation against real accuracy numbers, swap in a
real image set (e.g. a folder of photos) — see make_calib_set(images_dir=...).
"""
import os
import numpy as np


def _gradient(rng, freq_x, freq_y, phase):
    yy, xx = np.mgrid[0:224, 0:224].astype(np.float32) / 224.0
    ch = [0.5 + 0.4 * np.sin(freq_x * xx + phase[0]) * np.cos(freq_y * yy + phase[1]),
          0.5 + 0.4 * np.cos(freq_y * yy + phase[2] + xx),
          0.5 + 0.4 * np.sin(freq_x * xx + freq_y * yy + phase[0])]
    return np.clip(255 * np.stack(ch, -1), 0, 255).astype(np.uint8)


def _checkerboard(rng, cell):
    yy, xx = np.mgrid[0:224, 0:224]
    board = ((yy // cell + xx // cell) % 2).astype(np.float32)
    colors = rng.integers(30, 226, (2, 3))
    img = np.where(board[..., None] > 0, colors[0], colors[1])
    return img.astype(np.uint8)


def _blobs(rng, n_blobs):
    img = rng.integers(0, 60, (224, 224, 3), dtype=np.uint8)
    for _ in range(n_blobs):
        cy, cx = rng.integers(20, 204, 2)
        r = rng.integers(10, 45)
        color = rng.integers(0, 256, 3)
        yy, xx = np.mgrid[0:224, 0:224]
        mask = (yy - cy) ** 2 + (xx - cx) ** 2 < r * r
        img[mask] = color
    return img


def _stripes(rng, width, angle_steep):
    yy, xx = np.mgrid[0:224, 0:224]
    coord = xx if not angle_steep else (xx + yy)
    band = ((coord // width) % 2).astype(np.uint8)
    colors = rng.integers(20, 236, (2, 3))
    img = np.where(band[..., None] > 0, colors[0], colors[1]).astype(np.uint8)
    return img


def _textured_noise(rng, smooth_sigma):
    """Low/mid-frequency textured noise: random field, box-blurred."""
    base = rng.integers(0, 256, (224, 224, 3)).astype(np.float32)
    if smooth_sigma > 0:
        k = max(1, int(smooth_sigma))
        pad = k
        padded = np.pad(base, ((pad, pad), (pad, pad), (0, 0)), mode="edge")
        cum = np.cumsum(np.cumsum(padded, axis=0), axis=1)
        H, W = 224, 224
        out = (cum[2*pad:2*pad+H, 2*pad:2*pad+W] - cum[0:H, 2*pad:2*pad+W]
               - cum[2*pad:2*pad+H, 0:W] + cum[0:H, 0:W]) / ((2*pad) ** 2)
        base = out
    return np.clip(base, 0, 255).astype(np.uint8)


def make_calib_set(n: int = 32, seed: int = 0, images_dir: str = None) -> list:
    """
    Returns a list of n (224,224,3) uint8 images.

    images_dir: if given, loads *.jpg/*.jpeg/*.png from that folder instead
    (real images — use this for final accuracy validation).
    """
    if images_dir:
        from PIL import Image
        files = sorted(f for f in os.listdir(images_dir)
                       if f.lower().endswith((".jpg", ".jpeg", ".png")))
        imgs = []
        for f in files[:n]:
            im = Image.open(os.path.join(images_dir, f)).convert("RGB")
            w, h = im.size
            s = 224 / min(w, h)
            im = im.resize((round(w * s), round(h * s)), Image.BICUBIC)
            w, h = im.size
            left, top = (w - 224) // 2, (h - 224) // 2
            imgs.append(np.asarray(im.crop((left, top, left + 224, top + 224)), np.uint8))
        return imgs

    rng = np.random.default_rng(seed)
    generators = [
        lambda r: _gradient(r, r.uniform(2, 10), r.uniform(2, 10), r.uniform(0, 6, 3)),
        lambda r: _checkerboard(r, int(r.integers(4, 40))),
        lambda r: _blobs(r, int(r.integers(3, 12))),
        lambda r: _stripes(r, int(r.integers(3, 30)), bool(r.integers(0, 2))),
        lambda r: _textured_noise(r, r.uniform(0, 8)),
        lambda r: r.integers(0, 256, (224, 224, 3), dtype=np.uint8),   # uniform noise
    ]
    imgs = []
    for i in range(n):
        gen = generators[i % len(generators)]
        imgs.append(gen(rng))
    return imgs


if __name__ == "__main__":
    imgs = make_calib_set(8)
    for i, im in enumerate(imgs):
        print(i, im.shape, im.dtype, "mean", im.mean().round(1))
