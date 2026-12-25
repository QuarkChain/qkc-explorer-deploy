#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo '缺少 Python 3.9+。Ubuntu 可手工安装：sudo apt-get install -y python3' >&2
  exit 1
fi

python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || {
  echo '需要 Python 3.9+，请升级 Python 后重试。' >&2
  exit 1
}

exec python3 scripts/deploy.py "$@"
