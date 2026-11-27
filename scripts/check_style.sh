#!/usr/bin/env bash
# Style gate for platform-owned Python sources: formatter and lint must both pass.
# Exit 0 = clean, 1 = findings, 2 = not executed (tool missing, wrong version or tool error).
set -uo pipefail
cd "$(dirname "$0")/.."

pinned=""
if [ -f requirements-dev.txt ]; then
  pinned="$(sed -n 's/^ruff==\([0-9][0-9.]*\)[[:space:]]*$/\1/p' requirements-dev.txt | head -n 1)"
fi
if [ -z "$pinned" ]; then
  echo "风格门禁未执行：requirements-dev.txt 未固定 ruff 版本" >&2
  exit 2
fi

if python3 -m ruff --version >/dev/null 2>&1; then
  runner=(python3 -m ruff)
elif [ -x .venv/bin/python ] && .venv/bin/python -m ruff --version >/dev/null 2>&1; then
  runner=(.venv/bin/python -m ruff)
elif command -v ruff >/dev/null 2>&1; then
  runner=(ruff)
else
  echo "风格门禁未执行：找不到 ruff。请在隔离虚拟环境执行 pip install -r requirements-dev.txt 后重试" >&2
  exit 2
fi

actual="$("${runner[@]}" --version 2>/dev/null | awk '{print $2}')"
if [ "$actual" != "$pinned" ]; then
  echo "风格门禁未执行：ruff 版本为 ${actual:-未知}，requirements-dev.txt 固定为 $pinned" >&2
  exit 2
fi

status=0
for step in "format --check" "check"; do
  # shellcheck disable=SC2086
  "${runner[@]}" $step --no-cache .
  code=$?
  if [ "$code" -eq 1 ]; then
    status=1
  elif [ "$code" -ne 0 ]; then
    echo "风格门禁未执行：ruff $step 异常退出（$code）" >&2
    exit 2
  fi
done
exit "$status"
