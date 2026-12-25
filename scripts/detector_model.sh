#!/usr/bin/env bash
# Downloads the injection classifier (Apache-2.0, about 270 MB) into .tools/detector, pinned and checked.
# https://huggingface.co/Horizon-Labs/prompt-injection-guard-small
set -euo pipefail
cd "$(dirname "$0")/.."
D=$(readlink -f .tools)/detector; mkdir -p "$D"
R=https://huggingface.co/Horizon-Labs/prompt-injection-guard-small/resolve/e06f9626dc214338093993e1ac7a6bc687b1a555
[ -f "$D/model.onnx" ] || curl -fsSL -o "$D/model.onnx" "$R/onnx/model_quantized.onnx"
[ -f "$D/tokenizer.json" ] || curl -fsSL -o "$D/tokenizer.json" "$R/tokenizer.json"
(cd "$D" && sha256sum -c --quiet "$OLDPWD/scripts/detector_model.sha256") && echo "detector ready: $D"
