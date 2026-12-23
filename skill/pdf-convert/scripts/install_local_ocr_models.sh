#!/usr/bin/env bash
# Cross-platform 1-command installer for /pdf-convert v4.2.0 Local OCR runtime & GGUF models.
# Installs llama.cpp b13597 + Dual-Xiaomi Q8_0 (~1.8 GB, or ~3.0 GB with --with-hunyuan)
# into ~/.local/share/pdf-local-ocr/{bin,models} (no sudo required).
set -euo pipefail

WITH_HUNYUAN=0
for arg in "$@"; do
  case "$arg" in
    --with-hunyuan) WITH_HUNYUAN=1 ;;
    -h|--help)
      echo "Usage: $0 [--with-hunyuan]"
      echo "  Installs llama.cpp b13597 + Xiaomi-OCR-0 (ZH/EN) + Xiaomi-OCR-0-vi (VI/EN) into ~/.local/share/pdf-local-ocr"
      echo "  --with-hunyuan : Also downloads HunyuanOCR Q8_0 (~1.25 GB) for commercial Vietnamese scan OCR"
      exit 0
      ;;
  esac
done

ROOT="${PDF_LOCAL_OCR_ROOT:-$HOME/.local/share/pdf-local-ocr}"
BIN_DIR="$ROOT/bin"
MODEL_DIR="$ROOT/models"
mkdir -p "$BIN_DIR" "$MODEL_DIR"

OS="$(uname -s)"
ARCH="$(uname -m)"
TAG="b13597"
ARCHIVE=""

if [[ "$OS" == "Darwin" && "$ARCH" == "arm64" ]]; then
  ARCHIVE="llama-${TAG}-bin-macos-arm64.tar.gz"
elif [[ "$OS" == "Linux" && ("$ARCH" == "aarch64" || "$ARCH" == "arm64") ]]; then
  ARCHIVE="llama-${TAG}-bin-ubuntu-arm64.tar.gz"
elif [[ "$OS" == "Linux" && "$ARCH" == "x86_64" ]]; then
  if command -v nvidia-smi >/dev/null 2>&1; then
    ARCHIVE="llama-${TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz"
  else
    ARCHIVE="llama-${TAG}-bin-ubuntu-x64.tar.gz"
  fi
else
  echo "Unsupported OS/ARCH: ${OS}/${ARCH}. Please download llama.cpp ${TAG} manually into ${BIN_DIR}/llama-${TAG}/." >&2
  exit 1
fi

echo "==> [1/2] Installing llama.cpp (${ARCHIVE}) into ${BIN_DIR}/llama-${TAG} ..."
mkdir -p "${BIN_DIR}/llama-${TAG}"
TMP_TAR="${BIN_DIR}/${ARCHIVE}"
curl -sS -L --fail -o "$TMP_TAR" "https://github.com/ggml-org/llama.cpp/releases/download/${TAG}/${ARCHIVE}"
tar -xzf "$TMP_TAR" -C "${BIN_DIR}/llama-${TAG}" --strip-components=1 2>/dev/null || tar -xzf "$TMP_TAR" -C "${BIN_DIR}/llama-${TAG}"
rm -f "$TMP_TAR"

echo "==> [2/2] Downloading Dual-Xiaomi Q8_0 OCR GGUF models into ${MODEL_DIR} ..."
dl() {
  local dst="$1" url="$2"
  echo "  -> $(basename "$dst")"
  curl -L --fail -C - -o "$dst" "$url"
}

dl "$MODEL_DIR/Xiaomi-OCR-0.Q8_0.gguf"            "https://huggingface.co/prithivMLmods/Xiaomi-OCR-0-GGUF/resolve/main/Xiaomi-OCR-0.Q8_0.gguf"
dl "$MODEL_DIR/Xiaomi-OCR-0.mmproj-q8_0.gguf"     "https://huggingface.co/prithivMLmods/Xiaomi-OCR-0-GGUF/resolve/main/Xiaomi-OCR-0.mmproj-q8_0.gguf"
dl "$MODEL_DIR/Xiaomi-OCR-0-vi.Q8_0.gguf"         "https://huggingface.co/mradermacher/Xiaomi-OCR-0-vi-GGUF/resolve/main/Xiaomi-OCR-0-vi.Q8_0.gguf"
dl "$MODEL_DIR/Xiaomi-OCR-0-vi.mmproj-Q8_0.gguf"  "https://huggingface.co/mradermacher/Xiaomi-OCR-0-vi-GGUF/resolve/main/Xiaomi-OCR-0-vi.mmproj-Q8_0.gguf"

if [[ "$WITH_HUNYUAN" == "1" ]]; then
  dl "$MODEL_DIR/HunyuanOCR-Q8_0.gguf"            "https://huggingface.co/ggml-org/HunyuanOCR-GGUF/resolve/main/HunyuanOCR-Q8_0.gguf"
  dl "$MODEL_DIR/mmproj-HunyuanOCR-Q8_0.gguf"     "https://huggingface.co/ggml-org/HunyuanOCR-GGUF/resolve/main/mmproj-HunyuanOCR-Q8_0.gguf"
fi

echo "==> Done! Installed under ${ROOT}."
find "$BIN_DIR" -name "llama-server" -maxdepth 3
ls -lh "$MODEL_DIR"
