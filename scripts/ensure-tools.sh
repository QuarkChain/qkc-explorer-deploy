#!/usr/bin/env bash
set -euo pipefail

# 1. 仅检查环境；安装软件、启动 Docker 和处理权限由使用者手工完成。
if [[ "$(uname -s)" != Linux ]]; then
  echo '部署目标必须是 Linux，前端和代理使用 host 网络。' >&2
  exit 1
fi

mode=${1:-base}

if ! command -v docker >/dev/null 2>&1; then
  echo '缺少 Docker。Ubuntu 软件源安装命令：sudo apt-get install -y docker.io' >&2
  exit 1
fi

if ! docker info >/dev/null 2>&1; then
  echo 'Docker 不可用。请先运行 docker info 查看原因。' >&2
  echo '未启动时手工运行 sudo systemctl start docker；权限不足时用 sudo 重新运行原部署命令。' >&2
  exit 1
fi

# 2. 卸载只需要 Docker；启动、状态和日志还需要 Compose。
if [[ "$mode" == uninstall ]]; then
  exit 0
fi

version=$(docker compose version --short 2>/dev/null) || version='未安装'

if [[ "$version" =~ ([0-9]+)\.([0-9]+)\.([0-9]+) ]] && ((
  BASH_REMATCH[1] > 2 ||
  (BASH_REMATCH[1] == 2 && (
    BASH_REMATCH[2] > 24 ||
    (BASH_REMATCH[2] == 24 && BASH_REMATCH[3] >= 4)
  ))
)); then
  docker compose version
else
  echo "需要 Docker Compose >= 2.24.4，当前：${version}。" >&2
  echo 'Ubuntu 软件源：sudo apt-get install -y docker-compose-v2' >&2
  echo 'Docker 官方软件源：sudo apt-get install -y docker-compose-plugin' >&2
  exit 1
fi

# 3. 拉取源码需要 Git；已有部署的状态、日志和停止操作不需要 Git。
if [[ "$mode" == base || "$mode" == buildx ]]; then
  if ! command -v git >/dev/null 2>&1; then
    echo '缺少 Git。Ubuntu 安装命令：sudo apt-get install -y git' >&2
    exit 1
  fi
fi

# 4. 仅在需要构建前端镜像时检查 Buildx。
if [[ "$mode" == buildx ]] && ! docker buildx version; then
  echo '缺少可用的 Buildx。' >&2
  echo 'Ubuntu 软件源：sudo apt-get install -y docker-buildx' >&2
  echo 'Docker 官方软件源：sudo apt-get install -y docker-buildx-plugin' >&2
  exit 1
fi
