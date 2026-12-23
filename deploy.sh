#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
entrypoint="$PWD/$(basename "$0")"

if [[ $# -gt 0 && "$1" != -h && "$1" != --help ]]; then
  if [[ ! "$1" =~ ^[a-z][a-z0-9-]*$ ]]; then
    echo '非法网络名' >&2
    exit 1
  fi
  if [[ "$EUID" != 0 && -e qkc && ! -w qkc ]]; then
    exec sudo bash "$entrypoint" "$@"
  fi
  if [[ "${2:-up}" == up ]]; then
    if [[ ! -f "networks/$1.json" && ! -f "networks/$1.local.json" ]]; then
      echo "找不到网络配置: networks/$1.json" >&2
      exit 1
    fi
    if bash scripts/ensure-tools.sh; then
      :
    else
      result=$?
      if [[ "$result" == 77 ]]; then
        exec sudo bash "$entrypoint" "$@"
      fi
      exit "$result"
    fi
  elif [[ "$EUID" != 0 ]] && command -v docker >/dev/null 2>&1 && ! docker info >/dev/null 2>&1; then
    exec sudo bash "$entrypoint" "$@"
  fi
fi

exec python3 scripts/deploy.py "$@"
