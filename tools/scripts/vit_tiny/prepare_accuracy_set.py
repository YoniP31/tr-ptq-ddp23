#!/usr/bin/env python3
"""
tools/scripts/vit_tiny/prepare_accuracy_set.py — build a small pool of real,
labeled ImageNet photos for FPGA accuracy evaluation (see
fpga/pyshell/run_accuracy_batch.py, which consumes the output of this script).

Source: EliSchwartz/imagenet-sample-images (MIT-licensed, one real photo per
ImageNet-1k class, filename = "<synset>_<class_name>.JPEG"). Ground-truth class
index is recovered by matching the filename's class name against torchvision's
canonical 1000-class ImageNet ordering (ViT_B_16_Weights.DEFAULT.meta['categories'])
-- the SAME ordering tools/models/vit_tiny.py's load_from_timm checkpoint uses --
so no separate synset->index table is needed.

Writes:
  tools/data/vit_tiny/accuracy_images/<idx>_<class_name>.jpg
  tools/data/vit_tiny/accuracy_images/labels.csv   (filename,class_index,class_name)

Usage:
  python3 tools/scripts/vit_tiny/prepare_accuracy_set.py --n 50 --seed 0
"""
import argparse, csv, io, os, random, re, sys, urllib.request

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
OUT_DIR = os.path.join(ROOT, "tools", "data", "vit_tiny", "accuracy_images")

GITHUB_API_LIST = (
    "https://api.github.com/repos/EliSchwartz/imagenet-sample-images/contents/"
)
RAW_BASE = "https://raw.githubusercontent.com/EliSchwartz/imagenet-sample-images/master/"


def _normalize(name: str) -> str:
    name = name.lower().replace("_", " ")
    name = re.sub(r"[^a-z0-9 ]", "", name)
    return re.sub(r"\s+", " ", name).strip()


def _canonical_categories():
    from torchvision.models import ViT_B_16_Weights
    return ViT_B_16_Weights.DEFAULT.meta["categories"]


def _list_source_files():
    import json
    with urllib.request.urlopen(GITHUB_API_LIST, timeout=30) as resp:
        data = json.load(resp)
    return sorted(d["name"] for d in data if d["name"].lower().endswith((".jpeg", ".jpg")))


def _class_name_from_filename(fname: str) -> str:
    # "n01440764_tench.JPEG" -> "tench" ; "n01514859_hen.JPEG" -> "hen"
    stem = os.path.splitext(fname)[0]
    return stem.split("_", 1)[1] if "_" in stem else stem


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=50, help="pool size to fetch")
    ap.add_argument("--seed", type=int, default=0, help="random class-selection seed")
    args = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)

    print("[prepare_accuracy_set] fetching canonical class list (torchvision)...")
    categories = _canonical_categories()
    norm_to_idx = {_normalize(c): i for i, c in enumerate(categories)}

    print("[prepare_accuracy_set] listing source images...")
    files = _list_source_files()
    print(f"[prepare_accuracy_set] {len(files)} candidate images found")

    rng = random.Random(args.seed)
    rng.shuffle(files)

    labels_path = os.path.join(OUT_DIR, "labels.csv")
    rows = []
    n_written = 0
    for fname in files:
        if n_written >= args.n:
            break
        class_name = _class_name_from_filename(fname)
        idx = norm_to_idx.get(_normalize(class_name))
        if idx is None:
            print(f"  [skip] no class-index match for '{class_name}' ({fname})")
            continue

        url = RAW_BASE + urllib.request.quote(fname)
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                img_bytes = resp.read()
        except Exception as e:
            print(f"  [skip] download failed for {fname}: {e}")
            continue

        out_name = f"{idx:04d}_{class_name.replace(' ', '_')}.jpg"
        out_path = os.path.join(OUT_DIR, out_name)
        # Re-save through PIL to normalize to a clean baseline JPEG (some source
        # files are CMYK/progressive, which downstream PIL opens fine too, but
        # normalizing here keeps gen_image.py's assumptions simple).
        from PIL import Image
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        im.save(out_path, "JPEG", quality=95)

        rows.append((out_name, idx, class_name))
        n_written += 1
        print(f"  [{n_written}/{args.n}] {out_name}  (class {idx}: {class_name})")

    with open(labels_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["filename", "class_index", "class_name"])
        w.writerows(rows)

    print(f"\n[prepare_accuracy_set] wrote {n_written} images + {labels_path}")
    if n_written < args.n:
        print(f"[prepare_accuracy_set] WARNING: requested {args.n}, only got {n_written} "
              f"(some source files failed to match/download -- rerun with a larger --n "
              f"pool or check the warnings above)")


if __name__ == "__main__":
    main()