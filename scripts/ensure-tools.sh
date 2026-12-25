#!/usr/bin/env bash
set -euo pipefail

# 1. 检查部署系统，仅支持 Linux。
if [[ "$(uname -s)" != Linux ]]; then
  echo '部署目标必须是 Linux（同机 RPC 转发和前端使用 host 网络）' >&2
  exit 1
fi

need_install=0
mode=${1:-base}

compose_ready() {
  local version

  version=$(docker compose version --short 2>/dev/null) || return 1

  if [[ "$version" =~ ([0-9]+)\.([0-9]+)\.([0-9]+) ]]; then
    ((
      BASH_REMATCH[1] > 2 ||
      (BASH_REMATCH[1] == 2 && (
        BASH_REMATCH[2] > 24 ||
        (BASH_REMATCH[2] == 24 && BASH_REMATCH[3] >= 4)
      ))
    ))
  else
    return 1
  fi
}

# 2. 检查宿主机工具和版本，构建前端时额外检查 Buildx。
for command in python3 git docker; do
  command -v "$command" >/dev/null 2>&1 || need_install=1
done

if command -v docker >/dev/null 2>&1; then
  compose_ready || need_install=1

  if [[ "$mode" == buildx ]] && ! docker buildx version >/dev/null 2>&1; then
    need_install=1
  fi
fi

# 3. 缺少工具时，在 Ubuntu 24.04 上安装所需依赖。
if [[ "$need_install" == 1 ]]; then
  source /etc/os-release

  if [[ "$ID" != ubuntu || "$VERSION_ID" != 24.04 ]]; then
    echo '自动安装目前支持 Ubuntu 24.04；其他 Linux 请先安装 Python3、Git、Docker 和 Compose >=2.24.4；源码构建还需 Buildx。' >&2
    exit 1
  fi

  privilege=()
  if [[ "$EUID" != 0 ]]; then
    privilege=(sudo)
  fi

  "${privilege[@]}" apt-get update
  "${privilege[@]}" apt-get install -y python3 git ca-certificates

  if ! command -v docker >/dev/null 2>&1; then
    "${privilege[@]}" apt-get install -y docker.io
  fi

  if ! compose_ready; then
    if dpkg-query -W docker-ce-cli >/dev/null 2>&1; then
      "${privilege[@]}" apt-get install -y docker-compose-plugin
    else
      "${privilege[@]}" apt-get install -y docker-compose-v2
    fi
  fi

  if [[ "$mode" == buildx ]] && ! docker buildx version >/dev/null 2>&1; then
    if dpkg-query -W docker-ce-cli >/dev/null 2>&1; then
      "${privilege[@]}" apt-get install -y docker-buildx-plugin
    else
      "${privilege[@]}" apt-get install -y docker-buildx
    fi
  fi
fi

# 4. 确认 Docker 可用；必要时启动服务或通知部署入口提权重试。
if ! docker info >/dev/null 2>&1; then
  if [[ "$EUID" == 0 ]]; then
    systemctl start docker
  else
    echo 'Docker 尚未启动或当前用户无权限，将通过 sudo 继续首次部署。' >&2
    exit 77
  fi
fi

# 5. 最终确认 Docker 和 Compose 可用，并输出工具版本。
docker info >/dev/null

if ! compose_ready; then
  echo '安装后的 Compose 仍低于 2.24.4，请更新软件源后重试。' >&2
  exit 1
fi

docker compose version

if [[ "$mode" == buildx ]]; then
  docker buildx version
fi
