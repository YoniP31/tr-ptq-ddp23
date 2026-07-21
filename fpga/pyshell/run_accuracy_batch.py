#!/usr/bin/env python3
"""
fpga/pyshell/run_accuracy_batch.py — run N real, labeled images through the
FPGA (vit_inference, full 12-block real-hardware classification) and report
top-1 accuracy against ground truth.

Prerequisites (same as any single-image FPGA run, see docs/apps/vit_inference.md):
  - Board programmed (ddp23_prog_fpga_hir).
  - vit_inference already compiled AND loaded once this session:
        ddp23_comp_app  vit_inference
        ddp23_load_app  vit_inference
    This script only re-triggers execution per image (via pulp_pyshell.py,
    the same call ddp23_execute makes) -- it does NOT recompile or reload the
    app, since only the image changes between runs. Weights stay resident
    across runs via the DDR sentinel check; only the image is re-streamed.

Run from <work-root>\\runspace (the same directory ddp23_execute is normally
run from), so pulp_pyshell.py's relative file paths (..\\ddp23_pnx\\...)
resolve the same way they already do for single-image runs:

  python ..\\ddp23_pnx\\fpga\\pyshell\\run_accuracy_batch.py ^
      --images-dir ..\\ddp23_pnx\\tools\\data\\vit_tiny\\accuracy_images ^
      --labels     ..\\ddp23_pnx\\tools\\data\\vit_tiny\\accuracy_images\\labels.csv ^
      --n 15

See tools/scripts/vit_tiny/prepare_accuracy_set.py to build the labeled image
pool this script consumes.
"""
import argparse
import codecs
import csv
import os
import re
import subprocess
import sys
import time

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.normpath(os.path.join(THIS_DIR, "..", ".."))
GEN_IMAGE_PY = os.path.join(REPO_ROOT, "tools", "scripts", "vit_tiny", "gen_image.py")
PULP_PYSHELL_PY = os.path.join(THIS_DIR, "pulp_pyshell.py")

RESULT_RE = re.compile(
    r"\[RESULT\] Best of first \d+ classes: class\s+(\d+)\s+\(score: (-?\d+)\)"
)

# Force UTF-8 for every subprocess this script launches. On Windows, a child
# process's stdout encoding falls back to the system codepage (cp1252) when
# it isn't attached to a real console (e.g. piped via subprocess.run(...,
# text=True), as both gen_image() and run_inference() do below) -- any
# non-ASCII character in a print() anywhere down that chain (gen_image.py,
# pulp_pyshell.py, or anything they import) then raises UnicodeEncodeError.
_SUBPROCESS_ENV = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")


def load_labels(labels_path, images_dir, n):
    rows = []
    with open(labels_path, newline="") as f:
        for row in csv.DictReader(f):
            rows.append((row["filename"], int(row["class_index"]), row["class_name"]))
    if n is not None:
        rows = rows[:n]
    return rows


def gen_image(image_path):
    """Regenerate image_hex.txt (in the app source dir) for this image via the
    existing host-side quantization tool -- not reimplemented here."""
    proc = subprocess.run(
        ["python", GEN_IMAGE_PY, "--image", image_path],
        capture_output=True, text=True, encoding="utf-8", env=_SUBPROCESS_ENV,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gen_image.py failed for {image_path}:\n{proc.stderr}")


def run_inference(timeout_seconds, log_path):
    """The same call ddp23_execute makes: python pulp_pyshell.py <timeout>.
    Runs for the full timeout (pulp_pyshell.py has no early-exit-on-finish),
    so timeout should be set comfortably above the observed inference time.

    Streams the child's output live to this terminal (tee-style) instead of
    buffering it all until the process exits -- subprocess.run(capture_output=
    True) was swallowing the DDR weight/image load progress bars entirely
    (they'd only show up in the log file, after the fact, once the whole run
    finished). Reads raw bytes (not text=True) and decodes incrementally so
    the bars' carriage-return in-place updates survive intact instead of
    being mangled by universal-newline translation.

    The terminal gets the raw byte stream unchanged (so the bar's \\r
    in-place updates animate normally there), but the LOG FILE gets a
    filtered copy: \\r means "the in-progress line is about to be overwritten
    in place", so it discards whatever's been buffered for the current line
    instead of writing it, and \\n commits the current line and starts a new
    one. A plain text file has no notion of "overwrite in place" -- writing
    the raw stream to it (as an earlier version of this function did) meant
    hundreds of intermediate progress-bar frames, each separated only by
    \\r, all landed on one unreadable mega-line with no real newline between
    them until the load finished. This collapses that down to just the one
    frame that was actually left on screen at each real newline (mainly the
    final 100% line), matching what a human watching the terminal saw."""
    proc = subprocess.Popen(
        ["python", PULP_PYSHELL_PY, str(timeout_seconds)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        cwd=os.getcwd(), env=_SUBPROCESS_ENV, bufsize=0,
    )
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    all_text = []
    log_line = []

    def feed(text, log_f):
        sys.stdout.write(text)
        sys.stdout.flush()
        all_text.append(text)
        for ch in text:
            if ch == "\r":
                log_line.clear()
            elif ch == "\n":
                log_f.write("".join(log_line) + "\n")
                log_line.clear()
            else:
                log_line.append(ch)
        log_f.flush()

    with open(log_path, "w", encoding="utf-8", newline="") as log_f:
        while True:
            raw = proc.stdout.read(256)
            if not raw:
                break
            text = decoder.decode(raw)
            if text:
                feed(text, log_f)
        tail = decoder.decode(b"", final=True)
        if tail:
            feed(tail, log_f)
        if log_line:
            log_f.write("".join(log_line))
    proc.wait()
    return "".join(all_text)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--images-dir", required=True)
    ap.add_argument("--labels", required=True, help="labels.csv from prepare_accuracy_set.py")
    ap.add_argument("--n", type=int, default=None, help="number of images to evaluate (default: all in labels.csv)")
    ap.add_argument("--timeout", type=float, default=150.0,
                     help="per-image pulp_pyshell.py timeout, seconds (default 150; "
                          "observed full 12-block run is ~106s)")
    ap.add_argument("--out", default="accuracy_results.csv")
    ap.add_argument("--log-dir", default="accuracy_logs")
    args = ap.parse_args()

    rows = load_labels(args.labels, args.images_dir, args.n)
    if not rows:
        print("No images found in labels.csv (or --n 0) -- nothing to do.")
        return

    os.makedirs(args.log_dir, exist_ok=True)

    from torchvision.models import ViT_B_16_Weights
    categories = ViT_B_16_Weights.DEFAULT.meta["categories"]

    print(f"[run_accuracy_batch] {len(rows)} image(s), timeout={args.timeout}s/image, "
          f"estimated {len(rows) * args.timeout / 60:.1f} min max\n")

    n_correct = 0
    with open(args.out, "w", newline="", encoding="utf-8") as out_f:
        writer = csv.writer(out_f)
        writer.writerow(["image", "ground_truth_class", "ground_truth_name",
                          "predicted_class", "predicted_name", "score", "correct"])
        out_f.flush()

        for i, (filename, gt_class, gt_name) in enumerate(rows, 1):
            image_path = os.path.join(args.images_dir, filename)
            t0 = time.time()
            try:
                gen_image(image_path)
                log_path = os.path.join(args.log_dir, f"{i:03d}_{filename}.log")
                output = run_inference(args.timeout, log_path)
                m = RESULT_RE.search(output)
            except Exception as e:
                print(f"[{i}/{len(rows)}] {filename} -> ERROR: {e}")
                writer.writerow([filename, gt_class, gt_name, "", "", "", "ERROR"])
                out_f.flush()
                continue

            elapsed = time.time() - t0
            if not m:
                print(f"[{i}/{len(rows)}] {filename} -> no [RESULT] line found "
                      f"(timeout too short? see {log_path})  ({elapsed:.0f}s)")
                writer.writerow([filename, gt_class, gt_name, "", "", "", "NO_RESULT"])
                out_f.flush()
                continue

            pred_class, score = int(m.group(1)), int(m.group(2))
            pred_name = categories[pred_class] if pred_class < len(categories) else "?"
            correct = pred_class == gt_class
            n_correct += correct

            mark = "✓" if correct else "✗"
            print(f"[{i}/{len(rows)}] {filename} -> predicted {pred_class} ({pred_name}), "
                  f"truth {gt_class} ({gt_name}) {mark}  "
                  f"running acc: {n_correct}/{i}  ({elapsed:.0f}s)")

            writer.writerow([filename, gt_class, gt_name, pred_class, pred_name,
                              score, correct])
            out_f.flush()

    print(f"\n[run_accuracy_batch] DONE -- top-1 accuracy: {n_correct}/{len(rows)} "
          f"({100 * n_correct / len(rows):.1f}%)")
    print(f"[run_accuracy_batch] results: {args.out}   per-image logs: {args.log_dir}/")


if __name__ == "__main__":
    main()