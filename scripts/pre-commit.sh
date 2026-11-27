#!/usr/bin/env bash
# Optional Git hook: the fast static gates only, no tests. Enable with
#   ln -s ../../scripts/pre-commit.sh .git/hooks/pre-commit
set -uo pipefail
cd "$(git rev-parse --show-toplevel)"
export PLATFORM_ENV_FILE=/dev/null PLATFORM_PACKS=demo_pack PYTHONDONTWRITEBYTECODE=1

failed=0
run() {
  local label="$1"
  shift
  local output
  if ! output="$("$@" 2>&1)"; then
    echo "✗ $label"
    echo "$output"
    failed=1
  fi
}
run "代码风格（scripts/check_style.sh）" bash scripts/check_style.sh
run "回归清单（targeted_regression.py --audit）" python3 scripts/targeted_regression.py --audit
run "发行摘要（export_platform.py --check-seal）" python3 scripts/export_platform.py --check-seal
exit "$failed"
