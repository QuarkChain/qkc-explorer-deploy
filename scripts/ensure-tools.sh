#!/usr/bin/env bash
set -euo pipefail

# 1. Check prerequisites only; users install software, start Docker, and manage permissions manually.
if [[ "$(uname -s)" != Linux ]]; then
  echo 'The deployment target must be Linux; the frontend and proxy use host networking.' >&2
  exit 1
fi

mode=${1:-base}

if ! command -v docker >/dev/null 2>&1; then
  echo 'Docker is missing. Install from Ubuntu repositories: sudo apt-get install -y docker.io' >&2
  exit 1
fi

if ! docker info >/dev/null 2>&1; then
  echo 'Docker is unavailable. Run docker info to diagnose the problem.' >&2
  echo 'If Docker is stopped, run sudo systemctl start docker manually; for permission errors, rerun the original deployment command with sudo.' >&2
  exit 1
fi

# 2. Uninstall only requires Docker; startup, status, and logs also require Compose.
if [[ "$mode" == uninstall ]]; then
  exit 0
fi

version=$(docker compose version --short 2>/dev/null) || version='not installed'

if [[ "$version" =~ ([0-9]+)\.([0-9]+)\.([0-9]+) ]] && ((
  BASH_REMATCH[1] > 2 ||
  (BASH_REMATCH[1] == 2 && (
    BASH_REMATCH[2] > 24 ||
    (BASH_REMATCH[2] == 24 && BASH_REMATCH[3] >= 4)
  ))
)); then
  docker compose version
else
  echo "Docker Compose >= 2.24.4 is required; current version: ${version}." >&2
  echo 'Ubuntu repositories: sudo apt-get install -y docker-compose-v2' >&2
  echo 'Official Docker repository: sudo apt-get install -y docker-compose-plugin' >&2
  exit 1
fi

# 3. Fetching source requires Git; status, logs, and stopping existing deployments do not.
if [[ "$mode" == base || "$mode" == buildx ]]; then
  if ! command -v git >/dev/null 2>&1; then
    echo 'Git is missing. Install on Ubuntu: sudo apt-get install -y git' >&2
    exit 1
  fi
fi

# 4. Check Buildx only when a frontend image needs to be built.
if [[ "$mode" == buildx ]] && ! docker buildx version; then
  echo 'Buildx is missing or unavailable.' >&2
  echo 'Ubuntu repositories: sudo apt-get install -y docker-buildx' >&2
  echo 'Official Docker repository: sudo apt-get install -y docker-buildx-plugin' >&2
  exit 1
fi
