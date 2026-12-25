# QKC 浏览器部署

使用两条命令管理指定网络的浏览器。

```bash
./deploy.sh devnet
./deploy.sh devnet uninstall
```

**启动可以重复执行。** 已有的代码、镜像和数据库会复用。遇到网络、镜像或编译错误，修复后再次执行启动命令。密码和密钥跟随自己的数据库保存。

**卸载会删除指定网络的浏览器资源和数据。** 容器、Compose 网络、Docker 卷、PostgreSQL 目录、生成的 env、前端配置和部署记录都会清理。脚本记录它新拉取或构建的镜像，卸载最后一个引用该镜像的网络后删除镜像。仍有容器引用的镜像会保留，容器移除后可重跑卸载。

源码库、手填的网络配置、已安装的软件、QKC 节点和其他网络保持原样。预先存在的镜像、旧版脚本未登记的镜像和共享的 Docker 构建缓存由 Docker 管理。卸载后可以用同一条启动命令重新建立索引。

## 新服务器

QKC 节点需要已经运行，并且能提供各分片 RPC。目标是 Linux。Ubuntu 24.04 缺少 Git、Python、Docker 或 Compose 时，入口会通过 Ubuntu 软件源安装。其他 Linux 按提示准备环境。Compose 需要 2.24.4 或更新版本。前端需要现场编译时才检查 Buildx。

取得部署仓库后即可启动，脚本会通过公网 IP 查询服务自动探测当前机器的公网 IPv4。

```bash
cd qkc-explorer-deploy
./deploy.sh devnet
```

共享的网络配置保存 Chain ID、RPC 和访问端口，不固定部署机器的公网 IP。自动探测依次使用 api.ipify.org 和 checkip.amazonaws.com；使用域名、入口地址与出口 IP 不同或探测失败时，可运行 `PUBLIC_HOST=explorer.example.com ./deploy.sh devnet` 指定访问地址，只填 IP 或域名，不含协议和端口。解析后的地址保存在本地部署记录中，后续启动会重新解析。

需要自定义网络参数时，复制 `networks/devnet.json` 为 `networks/devnet.local.json` 后修改。后者优先且由 Git 忽略，也兼容通过 `public_host` 显式指定访问地址；`PUBLIC_HOST` 环境变量优先级最高。公开测试网和主网可以各用一份配置，填真实的 Chain ID、RPC 和访问端口，再用对应网络名启动。

- 同机节点只监听回环时，脚本检测 `docker0` 的地址并启动 RPC 转发。每条分片配置自己的 `relay_port`。节点在另外一台机器时，填写容器能访问的内网 RPC 地址。
- 官方后端镜像固定为已验证可拉取的 `9.0.2`。脚本在拉取对应的官方源码前确认镜像可用。换版本时，需要让缓存中的官方源码 checkout 与版本一致。
- 分片各自有一个后端和 PostgreSQL。脚本先在容器网络检查 `eth_chainId`，启动后端，然后等 `check_block` 的高度、哈希和交易数与节点一致。等待超时可通过 `backend_ready_timeout` 调整，默认 600 秒。
- 全部分片后端通过验收后，才准备前端。从 `frontend.repo` 拉取自定义前端仓库，按 `frontend.ref` 指定的提交或标签通过 Buildx 构建一次，同一镜像供所有分片使用。网站修改提交到该仓库后，更新 `ref` 即可指定新版本；已有源码检出与配置不同时，脚本提示手动切换。相同提交已有本地镜像时直接复用。
- 每条分片的网页和 API 经 Caddy 共用自己的公网端口。节点 RPC、内部后端端口和数据库留在服务器内部。示例使用 HTTP，公网需要允许 TCP 8101 和 8102。

成功后默认从外部浏览器打开 `http://公网IP:8101/block/30` 和 `http://公网IP:8102/block/30`。如果是新链，验收高度以配置中的 `check_block` 为准。

## 文件位置

```text
qkc/
  blockscout/                       官方后端 Git checkout
    docker-compose/qkc-shard.yml    本仓库生成的共享 override
    docker-compose/qkc-env/devnet/  分片 env 和数据库凭据
  modernized-qkc-frontend/          前端 fork 的 Git checkout
  deployments/devnet/               部署记录、前端 env 和 Caddy 配置
  data/devnet/                      每条分片的 PostgreSQL 数据
```

`qkc/` 由 Git 忽略。卸载会按网络名清理生成内容。最后一个网络卸载后，共用 override 也会移除。

部署入口管理自己在这个目录创建的资源。迁移旧的手动部署时先另行保存数据库和凭据。已有同名 Docker 项目时首次启动会停止，避免误接管旧服务。

## 查看运行情况

```bash
./deploy.sh devnet status
./deploy.sh devnet logs
./deploy.sh devnet check
./deploy.sh devnet check --public
```

`check` 将后端区块与节点 RPC 核对。`check --public` 还检查代理后的块 API 和网页 HTML。网页能正常取数仍以外部浏览器打开为准。如果只想暂时停服务并保留整个部署，可以运行 `./deploy.sh devnet down`，之后用启动命令恢复。
