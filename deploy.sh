#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  result=0
  bash scripts/ensure-tools.sh || result=$?
  if [[ "$result" == 77 ]]; then
    exec sudo bash "$PWD/deploy.sh" "$@"
  fi
  if [[ "$result" != 0 ]]; then
    exit "$result"
  fi
fi

exec python3 scripts/deploy.py "$@"
