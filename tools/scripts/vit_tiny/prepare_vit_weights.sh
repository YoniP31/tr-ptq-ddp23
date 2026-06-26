#!/bin/bash
# prepare_vit_weights.sh — one-shot ViT-Tiny weight preparation for vit_inference.
#
# Runs the weight pipeline and drops the simulator DDR image straight into the
# vit_inference app dir:
#
#     pack_weights.py     weights_int8/*.npy  -> weights.bin + weight_layout.h
#     gen_ddr_sim_mem.py  weights.bin         -> vit_inference/ddr_sim_mem.hex
#
# By default it assumes the INT8 export + calibration already exist
# (tools/data/vit_tiny/weights_int8/*.npy and tools/data/scales.h).  Pass --full
# to also re-run the (heavy, needs PyTorch) export and calibration first.
#
# Usage:
#   tools/scripts/vit_tiny/prepare_vit_weights.sh           # pack + gen DDR image
#   tools/scripts/vit_tiny/prepare_vit_weights.sh --full    # export + calibrate + pack + gen
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="python3"

if [ "$1" == "--full" ]; then
    echo "==> [1/4] export_vit_tiny.py"
    "$PY" "$SCRIPT_DIR/export_vit_tiny.py"
    echo "==> [2/4] calibrate_vit_tiny.py"
    "$PY" "$SCRIPT_DIR/calibrate_vit_tiny.py"
fi

echo "==> pack_weights.py"
"$PY" "$SCRIPT_DIR/pack_weights.py"

echo "==> gen_ddr_sim_mem.py"
"$PY" "$SCRIPT_DIR/gen_ddr_sim_mem.py"

echo "==> Done. DDR image is in apps/vit_inference/ddr_sim_mem.hex"
echo "    Run: ddp23_make APP=vit_inference XRUN_FLAGS=\"+define+DDR_INTRFC+PSD_DDR+SIM_PRELOAD_DDR\" TIMEOUT=50000000000"