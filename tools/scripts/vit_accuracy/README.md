# vit_accuracy

ViT-Tiny INT8 accuracy investigation (per-layer/per-stage diagnostics). Not part of the
build; see `docs/vit_inference_completion_plan.md` for the findings. Shared loaders live
in `_common.py`. Run from anywhere: `python3 tools/scripts/vit_accuracy/<script>.py --n 5`.
