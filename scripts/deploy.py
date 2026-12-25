#!/usr/bin/env python3
import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit

# 阅读入口：main() 分发命令；up() 启动部署；uninstall() 卸载部署。
# 功能分区：1. 配置检查；2. 源码和镜像；3. 配置生成与启动；4. 验收；5. 卸载。
ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / 'qkc'
BACKEND = WORK / 'blockscout'
FRONTEND = WORK / 'modernized-qkc-frontend'
OFFICIAL = 'https://github.com/blockscout/blockscout.git'
DEFAULT_BACKEND_VERSION = 'v9.0.2'
PROXY_IMAGE = 'caddy:2-alpine'
IMAGE_RECORD = WORK / 'images.json'


# 公共工具：执行命令、原子写入文件、生成 env 和发送 HTTP 请求。
def log(message, *, network=None, shard=None, section=False, error=False):
    labels = [network] if network else []
    if shard is not None:
        labels.append(f'分片 {shard["id"]}')
    prefix = ''.join(f'[{label}]' for label in labels)
    output = f'{prefix} {message}' if prefix else message
    if section:
        output = f'\n========== {output} =========='
    print(output, file=sys.stderr if error else sys.stdout, flush=True)


def run(*args, capture=False, cwd=None, env=None):
    result = subprocess.run([str(value) for value in args], cwd=cwd, env=env, text=True,
                            stdout=subprocess.PIPE if capture else None, check=True)
    return result.stdout.strip() if capture else None


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() and path.read_text() == content:
        return
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as temporary:
        try:
            temporary.write(content)
            temporary.close()
            os.replace(temporary.name, path)
        finally:
            Path(temporary.name).unlink(missing_ok=True)


def save(path, value):
    write(path, json.dumps(value, indent=2) + '\n')


def env_file(path, values):
    lines = []
    for key, value in values.items():
        value = str(value)
        if any(character in value for character in "\n\r'\0"):
            raise ValueError(f'{key} 包含不支持的 env 字符')
        lines.append(f"{key}='{value}'")
    write(path, '\n'.join(lines) + '\n')


def get(url, timeout=30):
    request = urllib.request.Request(url, headers={'User-Agent': 'qkc-explorer-deploy'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


# 1. 配置检查：确定本机访问地址，校验网络、分片、端口和版本参数。
def detect_public_host():
    for url in ('https://api.ipify.org', 'https://checkip.amazonaws.com'):
        try:
            address = ipaddress.IPv4Address(get(url, timeout=5).decode().strip())
            if address.is_global:
                print(f'检测到本机公网 IPv4: {address}', flush=True)
                return str(address)
        except (OSError, ValueError, UnicodeError):
            continue
    raise ValueError('无法自动检测公网 IPv4，请检查到 api.ipify.org 或 checkip.amazonaws.com 的网络连接后重试')


def validate(config):
    if not re.fullmatch(r'[A-Za-z0-9.-]+', config['public_host']):
        raise ValueError('public_host 应为公网 IPv4 或域名，不含协议/端口')
    ipaddress.IPv4Address(config.get('bind', '0.0.0.0'))
    frontend = config['frontend']
    if not frontend.get('repo') or not frontend.get('ref'):
        raise ValueError('需填写 frontend.repo 和 frontend.ref')
    timeout = config.get('backend_ready_timeout', 600)
    if type(timeout) is not int or timeout < 1:
        raise ValueError('backend_ready_timeout 必须是正整数秒')
    if not config['shards']:
        raise ValueError('至少需要一个分片')
    ports = set()
    chains = set()
    for shard in config['shards']:
        if not isinstance(shard['id'], int) or shard['id'] <= 0 or shard['id'] in chains:
            raise ValueError('分片 id 必须是唯一的正整数 Chain ID')
        chains.add(shard['id'])
        rpc = urlsplit(shard['rpc_url'])
        if rpc.scheme not in ('http', 'https') or not rpc.hostname or rpc.username or rpc.password:
            raise ValueError(f'{shard["id"]}: rpc_url 需为无账户密码的 HTTP(S) 地址')
        if rpc.hostname in ('localhost', '127.0.0.1') and (rpc.scheme != 'http' or rpc.path not in ('', '/') or rpc.query):
            raise ValueError('回环 RPC 转发仅支持 http://127.0.0.1:端口')
        for key in ('api_port', 'web_port', 'public_port', 'relay_port'):
            if key == 'relay_port' and rpc.hostname not in ('localhost', '127.0.0.1'):
                continue
            port = shard[key]
            if not isinstance(port, int) or not 1 <= port <= 65535 or port in ports:
                raise ValueError(f'{shard["id"]}: {key} 端口非法或重复')
            ports.add(port)
        if not isinstance(shard['check_block'], int) or shard['check_block'] < 0:
            raise ValueError('check_block 必须是非负整数')


# 2. 源码和镜像：复用已有资源，记录镜像归属，避免卸载时误删共享镜像。
def repository(path, url, ref):
    if not path.exists():
        with tempfile.TemporaryDirectory(prefix='.clone-', dir=path.parent) as temporary:
            checkout = Path(temporary) / 'source'
            run('git', 'clone', '--no-checkout', url, checkout)
            run('git', '-C', checkout, 'checkout', '--detach', ref)
            checkout.rename(path)
    origin = run('git', '-C', path, 'remote', 'get-url', 'origin', capture=True)
    if origin.removesuffix('.git') != url.removesuffix('.git'):
        raise ValueError(f'{path}: origin 与配置不符')
    if run('git', '-C', path, 'status', '--porcelain', '--untracked-files=no', capture=True):
        raise ValueError(f'{path}: 存在已修改源码，请先处理')
    revision = run('git', '-C', path, 'rev-parse', 'HEAD', capture=True)
    target = run('git', '-C', path, 'rev-parse', '--verify', ref + '^{commit}', capture=True)
    if revision != target:
        raise ValueError(f'{path}: 当前提交与配置 {ref} 不符，请手动切换版本')
    return revision


def image_id(image):
    result = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image],
                            capture_output=True, text=True)
    if result.returncode == 0:
        return result.stdout.strip()
    if 'No such image:' in result.stderr or 'No such object:' in result.stderr:
        return None
    raise ValueError(f'无法检查 Docker 镜像 {image}: {result.stderr.strip()}')


def image_records():
    return json.loads(IMAGE_RECORD.read_text()) if IMAGE_RECORD.is_file() else {}


def register_image(network, image, previous_id):
    records = image_records()
    if previous_id is None:
        installed_id = image_id(image)
        if installed_id is None:
            raise ValueError(f'未找到刚安装的镜像 {image}')
        records[image] = {'id': installed_id, 'networks': [network]}
    elif image in records and records[image]['id'] == previous_id:
        networks = records[image]['networks']
        if network in networks:
            return
        networks.append(network)
    else:
        return
    save(IMAGE_RECORD, records)


def ensure_image(network, image):
    previous_id = image_id(image)
    if previous_id is None:
        log(f'拉取镜像：{image}', network=network)
        run('docker', 'pull', image)
    register_image(network, image, previous_id)


def prepare_backend(network, config):
    version = config.get('backend_version', DEFAULT_BACKEND_VERSION)
    if not re.fullmatch(r'v?\d+\.\d+\.\d+', version):
        raise ValueError('backend_version 必须是正式版号，例如 v9.0.2')
    version = 'v' + version.lstrip('v')
    image = 'ghcr.io/blockscout/blockscout:' + version[1:]
    try:
        ensure_image(network, image)
    except subprocess.CalledProcessError:
        raise ValueError(f'无法拉取后端镜像 {image}，请检查镜像仓库或配置一个可用版本') from None
    revision = repository(BACKEND, OFFICIAL, version)
    for relative in ('docker-compose/geth.yml', 'docker-compose/services/backend.yml', 'docker-compose/services/db.yml'):
        if not (BACKEND / relative).is_file():
            raise ValueError(f'官方版本缺少 {relative}，需要适配模板')
    return version, revision


# 3. 配置生成与启动：按网络和分片隔离路径、Compose 项目和数据库。
def backend_env(network, shard):
    return BACKEND / 'docker-compose/qkc-env' / network / f'{shard["id"]}.env'


def postgres_path(network, shard):
    return WORK / 'data' / network / str(shard['id']) / 'postgres'


def backend_project(network, shard):
    return f'qkc-{network}-{shard["id"]}'


def project_resources(project, resource):
    return run('docker', resource, 'ls', '-q', '--filter',
               f'label=com.docker.compose.project={project}',
               *(['--all'] if resource == 'container' else []), capture=True).splitlines()


def read_env(path):
    values = {}
    for line in path.read_text().splitlines():
        key, _, value = line.partition('=')
        values[key] = value.strip("'")
    return values


def backend_command(network, shard, *args, capture=False):
    source = backend_env(network, shard)
    managed_keys = set(read_env(source)) | {'COMPOSE_PROFILES'}
    env = {key: value for key, value in os.environ.items() if key not in managed_keys}
    return run('docker', 'compose', '-p', backend_project(network, shard),
               '--project-directory', BACKEND / 'docker-compose', '--env-file', source,
               '-f', BACKEND / 'docker-compose/geth.yml', '-f', BACKEND / 'docker-compose/qkc-shard.yml',
               *args, capture=capture, env=env)


def web_command(directory, *args):
    run('docker', 'compose', '-p', f'qkc-{directory.name}-web', '--env-file', '/dev/null',
        '--project-directory', directory / 'web', '-f', directory / 'web/compose.json', *args)


def gateway_address(config):
    # 外部 RPC 直接访问；仅回环 RPC 需要探测宿主机的 Docker 网桥地址。
    if not any(urlsplit(shard['rpc_url']).hostname in ('localhost', '127.0.0.1') for shard in config['shards']):
        return ''
    gateway = config.get('rpc_gateway')
    if not gateway:
        if not shutil.which('ip'):
            raise ValueError('本机 RPC 转发需要 ip 命令，请安装 iproute2 或在网络配置中指定 rpc_gateway；外部 RPC 无需此工具')
        interfaces = json.loads(run('ip', '-j', '-4', 'addr', 'show', 'dev', 'docker0', capture=True))
        gateway = next((address['local'] for interface in interfaces for address in interface['addr_info'] if address['family'] == 'inet'), '')
    ipaddress.IPv4Address(gateway)
    return gateway


def generate_backend(network, config, version, gateway):
    # 所有分片共用 YAML，每个分片的差异写入独立 env。
    write(BACKEND / 'docker-compose/qkc-shard.yml', (ROOT / 'templates/qkc-shard.yml').read_text())
    for shard in config['shards']:
        rpc = urlsplit(shard['rpc_url'])
        relay = rpc.hostname in ('localhost', '127.0.0.1')
        shard['use_relay'] = relay
        shard['effective_rpc_url'] = f'http://{gateway}:{shard["relay_port"]}' if relay else shard['rpc_url']
        data = postgres_path(network, shard)
        source = backend_env(network, shard)
        if source.exists():
            # 重复部署沿用数据库密码和密钥，不能给已有数据库生成新凭据。
            old = read_env(source)
            if old.get('PG_DATA') != str(data) or not old.get('DB_PASSWORD') or not old.get('SECRET_KEY_BASE'):
                raise ValueError(f'{source}: 数据目录或凭据与现有部署不符')
            password, secret = old['DB_PASSWORD'], old['SECRET_KEY_BASE']
        else:
            if data.exists() and any(data.iterdir()):
                raise ValueError(f'{shard["id"]}: 已有数据库但缺少原凭据')
            password, secret = secrets.token_hex(32), secrets.token_hex(64)
        env_file(source, {
            'COMPOSE_PROJECT_NAME': backend_project(network, shard), 'DOCKER_TAG': version.lstrip('v'),
            'DOCKER_REPO': 'blockscout', 'SHARD_ID': shard['id'], 'RPC_URL': shard['effective_rpc_url'],
            'RPC_GATEWAY': gateway, 'RPC_PORT': rpc.port or 80, 'RELAY_PORT': shard.get('relay_port', 28545),
            'API_PORT': shard['api_port'], 'PG_DATA': data,
            'DB_PASSWORD': password, 'SECRET_KEY_BASE': secret})
        data.mkdir(parents=True, exist_ok=True)


def public_url(config, shard):
    return config.get('public_urls', {}).get(str(shard['id'])) or f'http://{config["public_host"]}:{shard["public_port"]}'


def generate_web(network, directory, config, image):
    web = {'name': f'qkc-{network}-web', 'services': {}}
    caddy = ['{\n admin off\n auto_https off\n}\n']
    for shard in config['shards']:
        chain = str(shard['id'])
        address = urlsplit(public_url(config, shard))
        port = address.port or (443 if address.scheme == 'https' else 80)
        frontend_env = directory / 'web' / f'{chain}.env'
        env_file(frontend_env, {
            'HOSTNAME': '127.0.0.1', 'PORT': shard['web_port'],
            'NEXT_PUBLIC_APP_PROTOCOL': address.scheme, 'NEXT_PUBLIC_APP_HOST': address.hostname,
            'NEXT_PUBLIC_APP_PORT': port, 'NEXT_PUBLIC_API_PROTOCOL': address.scheme,
            'NEXT_PUBLIC_API_HOST': address.hostname, 'NEXT_PUBLIC_API_PORT': port,
            'NEXT_PUBLIC_API_WEBSOCKET_PROTOCOL': 'wss' if address.scheme == 'https' else 'ws',
            'NEXT_PUBLIC_NETWORK_ID': chain,
            'NEXT_PUBLIC_NETWORK_NAME': shard['name'], 'NEXT_PUBLIC_NETWORK_SHORT_NAME': f'QKC {chain}',
            'NEXT_PUBLIC_NETWORK_CURRENCY_NAME': 'QuarkChain', 'NEXT_PUBLIC_NETWORK_CURRENCY_SYMBOL': 'QKC',
            'NEXT_PUBLIC_NETWORK_CURRENCY_DECIMALS': '18', 'NEXT_PUBLIC_NETWORK_VERIFICATION_TYPE': 'mining',
            'NEXT_PUBLIC_IS_TESTNET': str(config.get('is_testnet', True)).lower(),
            'NEXT_PUBLIC_INTERNAL_TXS_ENABLED': 'false', 'NEXT_PUBLIC_HOMEPAGE_CHARTS': '[]'})
        web['services'][f'web-{chain}'] = {
            'image': image, 'pull_policy': 'never',
            'network_mode': 'host', 'restart': 'unless-stopped', 'env_file': [str(frontend_env)]}
        caddy.append(f'''http://:{shard["public_port"]} {{
 bind {config.get("bind", "0.0.0.0")}
 @backend path /api /api/* /socket /socket/*
 handle @backend {{
  reverse_proxy 127.0.0.1:{shard["api_port"]}
 }}
 handle {{
  reverse_proxy 127.0.0.1:{shard["web_port"]}
 }}
}}
''')
    # 每个网络共用一个 Caddy，各分片按 public_port 转发到自己的前后端。
    proxy_config = '\n'.join(caddy)
    web['services']['proxy'] = {'image': PROXY_IMAGE, 'network_mode': 'host', 'restart': 'unless-stopped',
                               'labels': {'org.quarkchain.explorer.config': hashlib.sha256(proxy_config.encode()).hexdigest()},
                               'volumes': [f'{directory}/web/Caddyfile:/etc/caddy/Caddyfile:ro']}
    write(directory / 'web/Caddyfile', proxy_config)
    save(directory / 'web/compose.json', web)


def prepare_frontend(network, config):
    frontend = config['frontend']
    revision = repository(FRONTEND, frontend['repo'], frontend['ref'])
    image = f'qkc-explorer-frontend:{revision}'
    previous_id = image_id(image)
    if previous_id is None:
        log('构建前端镜像，所有分片共用；下方为 Buildx 输出', network=network)
        run('bash', ROOT / 'scripts/ensure-tools.sh', 'buildx')
        run('docker', 'buildx', 'build', '--load', '--progress=plain', '--build-arg',
            f'GIT_COMMIT_SHA={revision}', '-t', image, FRONTEND)
    else:
        log(f'复用前端镜像：{image}', network=network)
    register_image(network, image, previous_id)
    return image, revision


def up(network, directory, config, manifest):
    # 启动步骤 1：检查配置和已有资源，防止接管其他部署或混用分片数据。
    log('部署 1/5：检查配置和已有资源', network=network, section=True)
    validate(config)
    if manifest and manifest['phase'] == 'uninstalling':
        raise ValueError(f'上次卸载未完成，请先运行 ./deploy.sh {network} uninstall，再重新启动')
    if manifest is None:
        projects = [backend_project(network, shard) for shard in config['shards']] + [f'qkc-{network}-web']
        for project in projects:
            if any(project_resources(project, resource) for resource in ('container', 'volume', 'network')):
                raise ValueError(f'{project}: 已有其他部署资源，不能接管')
        manifest = {}
    else:
        old_ids = {shard['id'] for shard in manifest['config']['shards']}
        if old_ids != {shard['id'] for shard in config['shards']}:
            raise ValueError('已有部署的分片集合变了，请使用独立网络名或先卸载原部署')

    manifest.update(phase='preparing', config=config)
    save(directory / 'manifest.json', manifest)

    # 启动步骤 2：准备后端镜像和源码，生成公共 YAML 与各分片 env。
    log('部署 2/5：准备后端镜像、源码和分片配置', network=network, section=True)
    version, backend_sha = prepare_backend(network, config)
    log(f'后端版本 {version}，源码提交 {backend_sha}', network=network)
    gateway = gateway_address(config)
    generate_backend(network, config, version, gateway)
    manifest.update(phase='backend-starting', backend_version=version, backend_sha=backend_sha)
    save(directory / 'manifest.json', manifest)
    # 启动步骤 3：逐分片检查 RPC 的 Chain ID，启动数据库和索引后端。
    log('部署 3/5：逐分片启动后端', network=network, section=True)
    for shard in config['shards']:
        log('准备后端服务和依赖镜像', network=network, shard=shard, section=True)
        resolved = json.loads(backend_command(network, shard, '--profile', 'relay', '--profile', 'tools',
                                               'config', '--format', 'json', capture=True))
        services = ['backend', 'db', 'db-init', 'redis-db', 'rpc-check']
        if shard['use_relay']:
            services.append('rpc-forward')
        for image in dict.fromkeys(resolved['services'][service]['image'] for service in services):
            ensure_image(network, image)
        if shard['use_relay']:
            backend_command(network, shard, '--profile', 'relay', 'up', '-d', '--pull', 'never', 'rpc-forward')
        elif backend_command(network, shard, '--profile', 'relay', 'ps', '-q', 'rpc-forward', capture=True):
            backend_command(network, shard, '--profile', 'relay', 'stop', 'rpc-forward')
        log('校验 RPC Chain ID；下方为校验容器输出', network=network, shard=shard)
        backend_command(network, shard, '--profile', 'tools', 'run', '--rm', '--no-deps', '--pull', 'never', 'rpc-check')
        log('启动数据库、Redis 和后端；下方为 Compose 输出', network=network, shard=shard)
        backend_command(network, shard, 'up', '-d', '--pull', 'never', 'backend')

    # 启动步骤 4：等待所有分片的验收区块与 RPC 一致，再进入前端部署。
    log('部署 4/5：等待后端索引并验收区块', network=network, section=True)
    deadline = time.monotonic() + config.get('backend_ready_timeout', 600)
    for shard in config['shards']:
        log(f'等待区块 {shard["check_block"]} 完成索引', network=network, shard=shard)
        wait_for_backend(network, shard, deadline)
    manifest['phase'] = 'backend-ready'
    save(directory / 'manifest.json', manifest)

    # 启动步骤 5：构建或复用前端镜像，生成代理配置，启动网页并输出访问地址。
    log('部署 5/5：准备前端镜像并启动网页和代理', network=network, section=True)
    image, revision = prepare_frontend(network, config)
    log(f'前端源码提交 {revision}', network=network)
    ensure_image(network, PROXY_IMAGE)
    generate_web(network, directory, config, image)
    manifest.update(frontend_image=image, frontend_sha=revision)
    save(directory / 'manifest.json', manifest)
    web_command(directory, 'config', '--quiet')
    log('启动全部前端和 Caddy；下方为 Compose 输出', network=network)
    web_command(directory, 'up', '-d', '--pull', 'never')
    wait_for_web(network, config)
    manifest['phase'] = 'started'
    save(directory / 'manifest.json', manifest)
    status(network, directory, config)
    log('部署完成：后端、代理 API 和网页均已验收', network=network, section=True)
    for shard in config['shards']:
        log(public_url(config, shard), network=network, shard=shard)


# 4. 状态与验收：通过 RPC 和浏览器 API 比较同一高度的区块。
def status(network, directory, config):
    for shard in config['shards']:
        if backend_env(network, shard).exists():
            log('后端容器状态', network=network, shard=shard, section=True)
            backend_command(network, shard, '--profile', 'relay', 'ps', '-a')
    if (directory / 'web/compose.json').exists():
        log('全部前端和 Caddy 容器状态', network=network, section=True)
        web_command(directory, 'ps', '-a')


def rpc_block(network, shard):
    code = (
        'import json,sys,urllib.request; '
        'req=urllib.request.Request(sys.argv[1],data=sys.argv[2].encode(),headers={"Content-Type":"application/json"}); '
        'print(json.dumps(json.load(urllib.request.urlopen(req,timeout=15))["result"]))'
    )
    payload = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'eth_getBlockByNumber',
                          'params': [hex(shard['check_block']), False]})
    ensure_image(network, 'python:3.12-alpine')
    block = json.loads(run('docker', 'run', '--rm', '--pull', 'never', '--network', backend_project(network, shard) + '_default',
                           'python:3.12-alpine', 'python', '-c', code, shard['effective_rpc_url'], payload, capture=True))
    if not block:
        raise ValueError(f'{shard["id"]}: RPC 尚无验收区块 {shard["check_block"]}')
    return block


def check_block(origin, shard, block):
    # 同时核对区块哈希、高度和交易数量。
    url = f'{origin}/api/v2/blocks/{shard["check_block"]}'
    result = json.loads(get(url, timeout=5))
    if (result['hash'].lower() != block['hash'].lower()
            or int(result['height']) != int(block['number'], 16)
            or int(result['transactions_count']) != len(block['transactions'])):
        raise ValueError('区块高度、哈希或交易数不匹配')
    return result['hash']


def wait_for_backend(network, shard, deadline):
    origin = f'http://127.0.0.1:{shard["api_port"]}'
    block = None
    next_report = time.monotonic() + 30
    while True:
        try:
            if block is None:
                block = rpc_block(network, shard)
            block_hash = check_block(origin, shard, block)
            log(f'区块 {shard["check_block"]} 验收通过，哈希 {block_hash}', network=network, shard=shard)
            return
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
            if time.monotonic() >= deadline:
                raise ValueError(f'{shard["id"]}: 等待后端超时，{error}。修复后重新运行启动命令') from None
            if time.monotonic() >= next_report:
                log(f'仍在等待区块 {shard["check_block"]}，最近一次检查：{error}', network=network, shard=shard)
                next_report = time.monotonic() + 30
            time.sleep(3)


def wait_for_web(network, config):
    bind = config.get('bind', '0.0.0.0')
    host = '127.0.0.1' if bind == '0.0.0.0' else bind
    deadline = time.monotonic() + 180
    for shard in config['shards']:
        log('等待代理 API 和网页可用', network=network, shard=shard)
        block = rpc_block(network, shard)
        while True:
            try:
                origin = f'http://{host}:{shard["public_port"]}'
                check_block(origin, shard, block)
                if b'<html' not in get(f'{origin}/block/{shard["check_block"]}', timeout=5).lower():
                    raise ValueError('前端没有返回 HTML')
                log('代理 API 与网页验收通过', network=network, shard=shard)
                break
            except (OSError, ValueError, KeyError, TypeError) as error:
                if time.monotonic() >= deadline:
                    raise ValueError(f'{shard["id"]}: 网页启动验收超时：{error}。请运行 ./deploy.sh {network} logs 排查后重试') from None
                time.sleep(3)


def domain_urls(config, domains):
    domains = [domain.lower().rstrip('.') for domain in domains]
    for domain in domains:
        labels = domain.split('.')
        if (len(domain) > 253 or len(labels) < 2 or labels[-1].isdigit()
                or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)):
            raise ValueError(f'域名非法：{domain}，只填域名，不含协议、端口或路径')
    shards = config['shards']
    if len(domains) == len(shards) and len(set(domains)) == len(domains):
        return {str(shard['id']): f'https://{domain}' for shard, domain in zip(shards, domains)}
    if len(domains) == 1:
        return {str(shard['id']): f'https://{domains[0]}:{shard["public_port"]}' for shard in shards}
    raise ValueError('请提供一个共用域名，或按分片配置顺序为每个分片提供一个不同的域名')


def update_domain(network, directory, manifest, urls):
    if manifest['phase'] == 'uninstalling':
        raise ValueError('上次卸载未完成，请先完成卸载')
    if not manifest.get('frontend_image') or not (directory / 'web/compose.json').is_file():
        raise ValueError('前端尚未部署，请先运行启动命令')

    log('更新域名 1/3：保存各分片的 HTTPS 地址和前端配置', network=network, section=True)
    config = dict(manifest['config'], public_urls=urls)
    manifest.update(config=config, phase='frontend-updating')
    save(directory / 'manifest.json', manifest)
    generate_web(network, directory, config, manifest['frontend_image'])

    log('更新域名 2/3：重新创建前端容器，后端和数据库保持运行', network=network, section=True)
    services = [f'web-{shard["id"]}' for shard in config['shards']]
    web_command(directory, 'config', '--quiet')
    web_command(directory, 'up', '-d', '--no-deps', '--force-recreate', '--pull', 'never', *services)

    log('更新域名 3/3：验收本机统一入口并输出访问地址', network=network, section=True)
    wait_for_web(network, config)
    manifest['phase'] = 'started'
    save(directory / 'manifest.json', manifest)
    for shard in config['shards']:
        log(public_url(config, shard), network=network, shard=shard)


def check(config, network, public):
    log(f'验收：{"公网 API 和网页" if public else "后端 API"}', network=network, section=True)
    failures = []
    for shard in config['shards']:
        try:
            block = rpc_block(network, shard)
            origin = (public_url(config, shard) if public
                      else f'http://127.0.0.1:{shard["api_port"]}')
            block_hash = check_block(origin, shard, block)
            if public and b'<html' not in get(f'{origin}/block/{shard["check_block"]}').lower():
                raise ValueError('前端没有返回 HTML')
            log(f'{"公网 API 与 HTML" if public else "API"} 验收通过，区块 {shard["check_block"]}，哈希 {block_hash}', network=network, shard=shard)
        except (ValueError, KeyError, OSError, subprocess.CalledProcessError, TypeError) as error:
            failures.append(str(shard['id']))
            log(f'验收失败：{error}', network=network, shard=shard, error=True)
    if failures:
        raise ValueError('未通过分片: ' + ', '.join(failures))


# 5. 卸载清理：只操作部署目录和当前网络登记的资源。
def remove_tree(path):
    if not path.exists() and not path.is_symlink():
        return
    if path.resolve() != path or not path.is_relative_to(WORK):
        raise ValueError(f'拒绝删除部署目录之外或经过符号链接的路径: {path}')
    shutil.rmtree(path)


def remove_images(network):
    records = image_records()
    for image, record in list(records.items()):
        if network not in record['networks']:
            continue
        remaining = [name for name in record['networks'] if name != network]
        if remaining:
            record['networks'] = remaining
        elif image_id(image) != record['id']:
            del records[image]
        elif run('docker', 'container', 'ls', '--all', '--quiet', '--filter',
                 f'ancestor={record["id"]}', capture=True):
            log(f'镜像仍有容器引用，保留 {image}', network=network)
            continue
        else:
            run('docker', 'image', 'rm', image)
            del records[image]
        save(IMAGE_RECORD, records)
    if not records:
        IMAGE_RECORD.unlink(missing_ok=True)


def uninstall(network, directory, config):
    save(directory / 'manifest.json', {'phase': 'uninstalling', 'config': config})
    # 卸载步骤 1：按 Compose 项目移除本网络的容器、网络和卷。
    log('卸载 1/4：移除容器、网络和卷', network=network, section=True)
    projects = [f'qkc-{network}-web'] + [backend_project(network, shard) for shard in config['shards']]
    for project in projects:
        log(f'清理 Compose 项目：{project}', network=network)
        for resource, flags in (('container', ['-f']), ('network', []), ('volume', [])):
            ids = project_resources(project, resource)
            if ids:
                run('docker', resource, 'rm', *flags, *ids)

    # 卸载步骤 2：删除各分片数据库和生成的 env。
    log('卸载 2/4：删除数据库和分片配置', network=network, section=True)
    for shard in config['shards']:
        log('删除数据库目录', network=network, shard=shard)
        remove_tree(postgres_path(network, shard))
    remove_tree(WORK / 'data' / network)
    envs = BACKEND / 'docker-compose/qkc-env'
    remove_tree(envs / network)
    # 卸载步骤 3：清理不再共享的受管镜像和本网络部署记录。
    log('卸载 3/4：清理受管镜像和部署记录', network=network, section=True)
    remove_images(network)
    remove_tree(directory)

    # 卸载步骤 4：最后一个网络卸载后，清理公共配置和空目录。
    log('卸载 4/4：清理闲置公共配置和空目录', network=network, section=True)
    if not any((WORK / 'deployments').glob('*/manifest.json')):
        (BACKEND / 'docker-compose/qkc-shard.yml').unlink(missing_ok=True)
    for parent in (envs, WORK / 'deployments', WORK / 'data'):
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    log('卸载完成', network=network, section=True)


def uninstall_all():
    for directory in (WORK / 'deployments').glob('*'):
        if directory.is_dir() and not (directory / 'manifest.json').is_file():
            raise ValueError(f'{directory}: 缺少部署记录，请手工恢复 manifest.json 后再卸载')
    for directory in (BACKEND / 'docker-compose/qkc-env').glob('*'):
        if directory.is_dir() and not (WORK / 'deployments' / directory.name / 'manifest.json').is_file():
            raise ValueError(f'{directory.name}: 分片 env 仍存在但部署记录丢失，请手工恢复 manifest.json 后再卸载')
    log('完整卸载 1/3：卸载全部已登记网络', section=True)
    for path in sorted((WORK / 'deployments').glob('*/manifest.json')):
        manifest = json.loads(path.read_text())
        uninstall(path.parent.name, path.parent, manifest['config'])

    log('完整卸载 2/3：清理剩余受管镜像', section=True)
    networks = {network for record in image_records().values() for network in record['networks']}
    for network in sorted(networks):
        remove_images(network)

    log('完整卸载 3/3：删除 qkc/，包括下载的前后端 Git 仓库', section=True)
    remove_tree(WORK)
    log('完整卸载完成，系统软件和部署脚本仓库保留', section=True)


# 命令入口：检查宿主机环境，然后根据 action 分发到对应功能。
def main():
    # 入口步骤 1：解析命令，确认网络名和配置文件。
    parser = argparse.ArgumentParser(description='部署或卸载 QKC 浏览器')
    parser.add_argument('network', help='网络名；填写 uninstall 表示完整卸载全部网络和下载的源码')
    parser.add_argument('action', nargs='?', default='up', choices=['up', 'uninstall', 'status', 'logs', 'check', 'down', 'domain'])
    parser.add_argument('--public', action='store_true')
    parser.add_argument('--domain', nargs='+', help='domain 命令使用：一个共用域名保留分片端口；多个域名按分片顺序使用 HTTPS 443')
    args = parser.parse_args()
    network = args.network
    full_uninstall = network == 'uninstall'
    if full_uninstall and (args.action != 'up' or args.public or args.domain):
        parser.error('完整卸载命令为 ./deploy.sh uninstall，不需要其他参数')
    if (args.action == 'domain') != bool(args.domain):
        parser.error('更新域名请使用 ./deploy.sh <网络> domain --domain <域名>')
    action = 'uninstall' if full_uninstall else args.action
    if not re.fullmatch(r'[a-z][a-z0-9-]*', network):
        raise ValueError('非法网络名')
    source = ROOT / 'networks' / f'{network}.local.json'
    if not source.is_file():
        source = ROOT / 'networks' / f'{network}.json'
    if action == 'up' and not source.is_file():
        raise ValueError(f'找不到网络配置: networks/{network}.json')
    if action == 'uninstall' and not WORK.exists():
        log('没有部署资源需要清理')
        return

    # 入口步骤 2：只检查工具；加锁防止多个命令同时修改部署资源。
    log(f'执行命令：{action}；检查宿主机环境', network='全部网络' if full_uninstall else network, section=True)
    mode = 'base' if action == 'up' else ('uninstall' if action == 'uninstall' else 'runtime')
    run('bash', ROOT / 'scripts/ensure-tools.sh', mode)
    directory = WORK / 'deployments' / network
    lock = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if full_uninstall:
            uninstall_all()
            return
        # 入口步骤 3：读取本地部署记录，执行启动、卸载、状态或验收命令。
        manifest_path = directory / 'manifest.json'
        manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else None
        if args.action == 'up':
            log(f'读取网络配置：{source.name}', network=network)
            config = json.loads(source.read_text())
            if manifest and manifest['config'].get('public_urls'):
                config['public_urls'] = manifest['config']['public_urls']
                config['public_host'] = manifest['config']['public_host']
            else:
                config['public_host'] = detect_public_host()
            WORK.mkdir(mode=0o700, exist_ok=True)
            up(network, directory, config, manifest)
        elif manifest is None and args.action == 'uninstall':
            if directory.exists() or (BACKEND / 'docker-compose/qkc-env' / network).exists():
                raise ValueError(f'{network}: 缺少部署记录，请手工恢复 manifest.json 后再卸载')
            remove_images(network)
            log('没有已登记的部署，受管镜像清理完成', network=network)
        elif manifest is None:
            raise ValueError(f'{network} 没有已登记的部署，请先运行启动命令')
        elif args.action == 'uninstall':
            uninstall(network, directory, manifest['config'])
        elif args.action == 'status':
            log('部署记录阶段：' + manifest['phase'], network=network)
            status(network, directory, manifest['config'])
        elif args.action == 'check':
            check(manifest['config'], network, args.public)
        elif args.action == 'domain':
            update_domain(network, directory, manifest, domain_urls(manifest['config'], args.domain))
        else:
            manage(network, directory, manifest['config'], args.action)
    finally:
        os.close(lock)


def manage(network, directory, config, action):
    """查看各项目日志，或停止服务并保留数据库和部署配置。"""
    operation = '查看最近 100 行日志' if action == 'logs' else '停止服务并保留数据'
    log(operation, network=network, section=True)
    failures = []
    if (directory / 'web/compose.json').exists():
        try:
            log(f'前端和 Caddy：{operation}', network=network, section=True)
            web_command(directory, *(['logs', '--tail', '100'] if action == 'logs' else ['down']))
        except subprocess.CalledProcessError:
            failures.append('web')
    for shard in config['shards']:
        if backend_env(network, shard).exists():
            try:
                log(f'后端：{operation}', network=network, shard=shard, section=True)
                command = ('--profile', 'relay', 'logs', '--tail', '100') if action == 'logs' else (
                    '--profile', 'relay', '--profile', 'tools', 'down')
                backend_command(network, shard, *command)
            except subprocess.CalledProcessError:
                failures.append(str(shard['id']))
    if failures:
        raise ValueError('命令失败项目: ' + ', '.join(failures))
    log('日志输出完成' if action == 'logs' else '服务已停止，数据和配置已保留', network=network, section=True)


if __name__ == '__main__':
    os.umask(0o077)
    try:
        main()
    except subprocess.CalledProcessError as error:
        print(f'外部命令失败（退出码 {error.returncode}）。修复后重新执行原命令。', file=sys.stderr)
        sys.exit(1)
    except PermissionError as error:
        print(f'权限不足：{error}。请使用 sudo 手工重新运行同一条命令。', file=sys.stderr)
        sys.exit(1)
    except (ValueError, KeyError, OSError) as error:
        print(f'部署失败: {error}', file=sys.stderr)
        sys.exit(1)
