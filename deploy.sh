#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo 'Python 3.9+ is missing. Install it manually on Ubuntu: sudo apt-get install -y python3' >&2
  exit 1
fi

python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || {
  echo 'Python 3.9+ is required. Upgrade Python and try again.' >&2
  exit 1
}

exec python3 scripts/deploy.py "$@"
