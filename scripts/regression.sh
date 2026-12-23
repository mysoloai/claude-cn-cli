#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -n "${PYTHON:-}" ]; then
  PY="$PYTHON"
elif [ -x venv/bin/python ]; then
  PY="venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="python3"
else
  echo "python3 未找到（需要 Python 3.10+）" >&2
  exit 1
fi

echo "==> python: $($PY --version 2>&1)"
echo "==> compile"
"$PY" -m compileall -q backend

echo "==> unit tests"
"$PY" -m unittest discover -s tests -v

echo "==> git diff check"
if [ "$(git rev-parse --show-toplevel 2>/dev/null || true)" = "$(pwd -P)" ]; then
  git diff --check
else
  echo "==> 当前项目未初始化 Git：跳过差异检查"
fi

echo "==> regression passed"
