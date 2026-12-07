#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY_SCRIPT="${SCRIPT_DIR}/image_processor.py"

# 确保常见 Homebrew 路径在非交互式 Shell / Agent 环境中也能被探测到
for extra_dir in "/opt/homebrew/bin" "/opt/homebrew/opt/mozjpeg/bin" "/usr/local/opt/mozjpeg/bin" "/usr/local/bin"; do
  if [[ -d "${extra_dir}" && ":${PATH}:" != *":${extra_dir}:"* ]]; then
    export PATH="${extra_dir}:${PATH}"
  fi
done

find_python_with_pillow() {
  local candidates=()
  if [[ -n "${IMAGE_PROCESSOR_PYTHON:-}" ]]; then
    candidates+=("${IMAGE_PROCESSOR_PYTHON}")
  fi
  candidates+=(
    "python3"
    "/usr/local/bin/python3"
    "/usr/local/bin/python3-intel64"
    "/opt/homebrew/bin/python3"
    "/usr/bin/python3"
  )

  local py
  for py in "${candidates[@]}"; do
    if command -v "${py}" >/dev/null 2>&1; then
      if "${py}" -c "from PIL import Image, features; assert features.check('webp') and features.check('jpg')" >/dev/null 2>&1; then
        echo "${py}"
        return 0
      fi
    fi
  done
  return 1
}

if PY_BIN="$(find_python_with_pillow)"; then
  exec "${PY_BIN}" "${PY_SCRIPT}" "$@"
fi

if command -v uv >/dev/null 2>&1; then
  exec uv run --quiet --with pillow "${PY_SCRIPT}" "$@"
fi

echo "Error: 未找到支持 PNG/JPG/WebP 的 Python Pillow 环境。" >&2
echo "请安装 Pillow（例如：pip3 install pillow），或通过 IMAGE_PROCESSOR_PYTHON 指定可用的 python3 路径。" >&2
exit 1
