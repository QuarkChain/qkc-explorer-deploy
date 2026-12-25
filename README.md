# QKC 浏览器部署

团队内部调试工具：为已有 QKC 网络启动浏览器，用完后按网络或整体清理。脚本管理自己的容器、数据、配置、镜像和下载的源码；宿主机软件由使用者管理。

```bash
./deploy.sh devnet
./deploy.sh devnet uninstall
./deploy.sh uninstall
```

## 宿主机准备

目标是 Linux，建议使用 Ubuntu 24.04。需要 Python 3.9+、Git、可用的 Docker、Compose >= 2.24.4；构建前端镜像时需要 Buildx。Node.js、前后端运行环境和 PostgreSQL 都在容器里，不需要安装在宿主机。

脚本只检查环境，缺少工具时打印手工安装命令；不安装或卸载系统软件，不启动 Docker，也不自动提权。权限不足时，请手工用 `sudo` 重新运行同一条命令。

全新 Ubuntu 24.04 可先手工准备：

```bash
sudo apt-get update
sudo apt-get install -y python3 git ca-certificates docker.io docker-compose-v2 docker-buildx
sudo systemctl start docker
```

已有 Docker 时沿用原来的安装来源，按脚本提示补齐 Compose 或 Buildx 插件即可；使用 Docker 官方软件源时，插件包名是 `docker-compose-plugin`、`docker-buildx-plugin`。

## 启动网络

先确认 QKC 节点已经运行，`networks/<网络名>.json` 中的 Chain ID、RPC 和端口正确，再启动：

```bash
cd qkc-explorer-deploy
./deploy.sh devnet
```

默认前后端部署在同一台机器。首次启动通过 api.ipify.org、checkip.amazonaws.com 自动探测公网 IPv4，同时用于网站和浏览器访问 API 的地址。探测失败时检查服务器网络后重试。切换域名后，再次启动会沿用保存的域名，不再探测或覆盖为 IP。浏览器使用的 API 地址不能填 `127.0.0.1`，因为它指向访问者的电脑；服务器内部代理到后端仍使用回环地址。

需要机器专用配置时，复制为 `networks/devnet.local.json` 后修改；它优先于共享配置且由 Git 忽略。

- 外部 RPC 填容器能访问的地址。同机节点只监听 `127.0.0.1` 时，脚本会启动转发，需要 `ip` 命令探测 Docker 网桥地址；缺少时可手工安装 `iproute2`，或指定 `rpc_gateway`。当前 devnet 示例是同机 RPC，外部节点需修改 `rpc_url`。
- 后端使用 `backend_version` 指定的正式版本镜像和对应源码，默认 `v9.0.2`。前端从 `frontend.repo` 拉取 `frontend.ref` 指定的提交或标签，构建一次供所有分片共用。已有源码版本不符时，按提示手工切换版本。
- 启动分 5 步：检查配置 → 准备后端 → 逐分片启动 → 核对区块 → 启动并验收网页。日志包含网络、分片和步骤。
- 每个分片先校验 RPC Chain ID，再核对 `check_block` 的高度、哈希和交易数。后端等待超时通过 `backend_ready_timeout` 调整，默认 600 秒。
- 网页启动后，脚本等待最多 180 秒，检查代理后的区块 API 与 HTML；通过后才打印部署完成。浏览器中的脚本执行与资源加载仍需打开网页确认。
- 示例使用 HTTP，外部访问需要放行 TCP 8101 和 8102。启动后可打开 `http://公网IP:8101/block/30` 和 `http://公网IP:8102/block/30`。

**启动可以重复执行。** 不是直接跳过，而是重新检查并复用已有源码、镜像、数据库和密码。拉取、构建或验收失败时，修复原因后重跑原命令即可。

## 切换 HTTPS 域名

先在外层代理绑定域名和证书，把每个分片的整个入口（包括网页、`/api` 和 `/socket`）转发到对应的 `public_port`。然后批量更新前端：

```bash
# 共用一个域名，保留各分片端口：HTTPS 入口需对应监听这些端口
./deploy.sh devnet domain --domain explorer.example.com
# 结果：https://explorer.example.com:8101、https://explorer.example.com:8102

# 每个分片一个域名，都走标准 HTTPS 443，按网络配置中的分片顺序传入
./deploy.sh devnet domain --domain shard1.example.com shard2.example.com
# 结果：https://shard1.example.com、https://shard2.example.com
```

只填域名，不含协议、端口或路径。单分片传一个域名时也使用标准 HTTPS 443。命令同步修改网站、API 和 WebSocket 配置为 HTTPS/WSS，保存到本机部署记录，并重新创建所有前端容器。无需先执行 `down`，后端、数据库、内部端口和 Caddy 转发保持原样，不重新编译镜像。执行失败可重跑同一条命令。

命令验收本机入口，不自动配置 DNS、证书或外层代理。完成后可用 `./deploy.sh devnet check --public` 检查实际 HTTPS 域名下的 API 和网页，再用浏览器确认。

## 切换或同时运行网络

为 testnet、mainnet 各准备一份对应网络名的配置，然后直接使用相同命令：

```bash
./deploy.sh devnet uninstall
./deploy.sh testnet
```

也可同时运行多个网络。容器、数据库和配置按网络隔离；请为各网络指定不同的 `api_port`、`web_port`、`public_port` 和启用时的 `relay_port`。端口占用由 Docker 启动报错或网页验收失败提示，手工修改后重试。外部 RPC 的端口不受这个限制。

源码检出目录共用，建议各网络使用同一组前后端版本。需要改变已有部署的分片集合时，先卸载该网络再启动。

## 两种卸载

```bash
./deploy.sh devnet uninstall  # 删除指定网络，保留下载的源码
./deploy.sh uninstall         # 删除全部网络和整个 qkc/，包含下载的源码
```

两种卸载都会删除对应容器、Compose 网络、卷、数据库、生成的 env、网页配置和部署记录。脚本新拉取或构建的镜像，在没有其他网络或容器引用时删除；预先存在的镜像保留。卸载指定网络时，其他网络继续保留。

完整卸载按部署记录清理全部网络，并删除下载的前后端 Git 仓库。请保留 `qkc/deployments/` 下的部署记录；记录丢失时脚本提示手工恢复，不自动搜索和接管资源。部署脚本仓库、`networks/` 中的手工配置、系统软件、QKC 节点和 Docker 公共构建缓存保留；不会执行全局 `prune`。

数据库文件可能需要 root 权限删除，遇到权限提示时用 `sudo` 重跑卸载即可。卸载中断可以重跑；未完成卸载前会拒绝重新启动，避免误把删了一半的数据当作正常部署。

## 本地文件

```text
qkc/
  blockscout/                       官方后端 Git checkout
    docker-compose/qkc-shard.yml    本仓库生成的共享 override
    docker-compose/qkc-env/devnet/  分片 env 和数据库凭据
  modernized-qkc-frontend/          前端 fork 的 Git checkout
  deployments/devnet/               部署记录、前端 env 和 Caddy 配置
  data/devnet/                      每条分片的 PostgreSQL 数据
```

`qkc/` 由 Git 忽略。公共 YAML 不随分片数量变化，各分片参数由独立 env 提供。迁移已有手工部署时先另行保存数据库和凭据；脚本不会自动接管同名 Docker 项目。

## 查看运行情况

```bash
./deploy.sh devnet status
./deploy.sh devnet logs
./deploy.sh devnet check
./deploy.sh devnet check --public
```

`check` 将后端区块与节点 RPC 核对。`check --public` 还检查代理后的块 API 和网页 HTML。网页能正常取数仍以外部浏览器打开为准。如果只想暂时停服务并保留整个部署，可以运行 `./deploy.sh devnet down`，之后用启动命令恢复。
