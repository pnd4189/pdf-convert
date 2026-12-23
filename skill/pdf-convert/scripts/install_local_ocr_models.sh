#!/usr/bin/env bash
# Cross-platform 1-command installer for the /pdf-convert local OCR runtime & GGUF models (Tier 1).
# Installs llama.cpp b13597 + Dual-Xiaomi Q8_0 (~1.9 GB, or ~3.2 GB with --with-hunyuan)
# into ~/.local/share/pdf-local-ocr/{bin,models} (no sudo required). Every download is checked against the
# publisher's SHA-256, and files already in place are reused, so it is safe to run again.
set -euo pipefail

WITH_HUNYUAN=0
for arg in "$@"; do
  case "$arg" in
    --with-hunyuan) WITH_HUNYUAN=1 ;;
    -h|--help)
      echo "Usage: $0 [--with-hunyuan]"
      echo "  Installs llama.cpp b13597 + Xiaomi-OCR-0 (ZH/EN) + Xiaomi-OCR-0-vi (VI/EN) into ~/.local/share/pdf-local-ocr"
      echo "  --with-hunyuan : Also downloads HunyuanOCR Q8_0 (~1.3 GB) for commercial Vietnamese scan OCR"
      exit 0
      ;;
  esac
done

ROOT="${PDF_LOCAL_OCR_ROOT:-$HOME/.local/share/pdf-local-ocr}"
TAG="b13597"
RUNTIME_DIR="$ROOT/bin/llama-${TAG}"
MODEL_DIR="$ROOT/models"
mkdir -p "$RUNTIME_DIR" "$MODEL_DIR"

OS="$(uname -s)"
ARCH="$(uname -m)"
if [[ "$OS" == "Darwin" && "$ARCH" == "arm64" ]]; then
  ARCHIVE="llama-${TAG}-bin-macos-arm64.tar.gz"
  ARCHIVE_SHA=3bbd1c19990ab24a46a4b1642ccaf8cb4aacd15b8ec00cf941d77dc30fb7d2d9
elif [[ "$OS" == "Linux" && ("$ARCH" == "aarch64" || "$ARCH" == "arm64") ]]; then
  ARCHIVE="llama-${TAG}-bin-ubuntu-arm64.tar.gz"
  ARCHIVE_SHA=a4e8c22931fdd87fcc7b726be1a3a68105f482279c33df319bf70dbc49a8aa4a
elif [[ "$OS" == "Linux" && "$ARCH" == "x86_64" ]]; then
  if command -v nvidia-smi >/dev/null 2>&1; then
    ARCHIVE="llama-${TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz"
    ARCHIVE_SHA=0cb679f32be951cf3778ae05bcf9dc86129203de52454c26c42ce8fea7a59cac
  else
    ARCHIVE="llama-${TAG}-bin-ubuntu-x64.tar.gz"
    ARCHIVE_SHA=293962eee48528f6db337469c03056ab02c59c910e8951a18ba9022d304470d5
  fi
else
  echo "Unsupported OS/ARCH: ${OS}/${ARCH}. Please download llama.cpp ${TAG} manually into ${RUNTIME_DIR}/." >&2
  exit 1
fi

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1
}

dl() { # destination, sha256, url
  local dst="$1" sha="$2" url="$3"
  if [[ -f "$dst" && "$(sha256_of "$dst")" == "$sha" ]]; then
    echo "  already here: $(basename "$dst")"
    return 0
  fi
  curl -sS -L --fail --retry 3 -o "$dst.part" "$url" || return 1
  if [[ "$(sha256_of "$dst.part")" != "$sha" ]]; then
    rm -f "$dst.part"
    echo "Checksum mismatch, file discarded: $url" >&2
    return 1
  fi
  mv "$dst.part" "$dst"
  echo "  downloaded: $(basename "$dst")"
}

install_runtime() {
  local tar="$ROOT/bin/$ARCHIVE"
  if [[ -x "$RUNTIME_DIR/llama-server" ]]; then
    echo "  already here: llama.cpp ${TAG}"
    return 0
  fi
  dl "$tar" "$ARCHIVE_SHA" "https://github.com/ggml-org/llama.cpp/releases/download/${TAG}/${ARCHIVE}" || return 1
  tar -xzf "$tar" -C "$RUNTIME_DIR" --strip-components=1 || return 1
  rm -f "$tar"
}

HF=https://huggingface.co
echo "==> Installing ${ARCHIVE} and the OCR models into ${ROOT} ..."
pids=()
install_runtime & pids+=($!)
dl "$MODEL_DIR/Xiaomi-OCR-0.Q8_0.gguf" d9ffe7d9e873bf5f91f45078fdf65f5bef017f607c778b81a02b8cf2bcd090c7 \
  "$HF/prithivMLmods/Xiaomi-OCR-0-GGUF/resolve/main/Xiaomi-OCR-0.Q8_0.gguf" & pids+=($!)
dl "$MODEL_DIR/Xiaomi-OCR-0.mmproj-q8_0.gguf" f856902427a756a9779f8fbd6cc195af6f8836ba1ad3f197c5dc8de31b9abdd0 \
  "$HF/prithivMLmods/Xiaomi-OCR-0-GGUF/resolve/main/Xiaomi-OCR-0.mmproj-q8_0.gguf" & pids+=($!)
dl "$MODEL_DIR/Xiaomi-OCR-0-vi.Q8_0.gguf" fb47e7bf31c8241ba0baad2c35cd527b68e78e1017d75f56d183ed75da10f8d3 \
  "$HF/mradermacher/Xiaomi-OCR-0-vi-GGUF/resolve/main/Xiaomi-OCR-0-vi.Q8_0.gguf" & pids+=($!)
dl "$MODEL_DIR/Xiaomi-OCR-0-vi.mmproj-Q8_0.gguf" ba2396897dd0cb302090e8245920fa770c8d331ea7fd095e1ead43ee06662db2 \
  "$HF/mradermacher/Xiaomi-OCR-0-vi-GGUF/resolve/main/Xiaomi-OCR-0-vi.mmproj-Q8_0.gguf" & pids+=($!)
if [[ "$WITH_HUNYUAN" == "1" ]]; then
  dl "$MODEL_DIR/HunyuanOCR-Q8_0.gguf" cdafc794cafeae377868d7a40a70e282a737e39abe77c0d8b73614447b364a21 \
    "$HF/ggml-org/HunyuanOCR-GGUF/resolve/main/HunyuanOCR-Q8_0.gguf" & pids+=($!)
  dl "$MODEL_DIR/mmproj-HunyuanOCR-Q8_0.gguf" b77913164ff73d4c0dc4d994e236ed72bacbbe5c5db1ec9b2828627b46c32804 \
    "$HF/ggml-org/HunyuanOCR-GGUF/resolve/main/mmproj-HunyuanOCR-Q8_0.gguf" & pids+=($!)
fi

failed=0
for pid in "${pids[@]}"; do wait "$pid" || failed=1; done
if [[ "$failed" == 1 ]]; then
  echo "Some downloads failed; run the same command again, finished files are kept." >&2
  exit 1
fi
echo "==> Done. Installed under ${ROOT}."
ls -lh "$RUNTIME_DIR/llama-server" "$MODEL_DIR"
