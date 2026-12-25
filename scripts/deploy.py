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

# Start here: main() dispatches commands; up() starts deployments; uninstall() removes them.
# Sections: 1. Validation; 2. Source and images; 3. Configuration and startup; 4. Verification; 5. Uninstall.
ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / 'qkc'
BACKEND = WORK / 'blockscout'
FRONTEND = WORK / 'modernized-qkc-frontend'
OFFICIAL = 'https://github.com/blockscout/blockscout.git'
DEFAULT_BACKEND_VERSION = 'v9.0.2'
PROXY_IMAGE = 'caddy:2-alpine'
IMAGE_RECORD = WORK / 'images.json'


# Shared utilities: run commands, write files atomically, generate env files, and send HTTP requests.
def log(message, *, network=None, shard=None, section=False, error=False):
    labels = [network] if network else []
    if shard is not None:
        labels.append(f'shard {shard["id"]}')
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
            raise ValueError(f'{key} contains unsupported env characters')
        lines.append(f"{key}='{value}'")
    write(path, '\n'.join(lines) + '\n')


def get(url, timeout=30):
    request = urllib.request.Request(url, headers={'User-Agent': 'qkc-explorer-deploy'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


# 1. Validation: determine the public address and validate network, shard, port, and version settings.
def detect_public_host():
    for url in ('https://api.ipify.org', 'https://checkip.amazonaws.com'):
        try:
            address = ipaddress.IPv4Address(get(url, timeout=5).decode().strip())
            if address.is_global:
                print(f'Detected public IPv4 address: {address}', flush=True)
                return str(address)
        except (OSError, ValueError, UnicodeError):
            continue
    raise ValueError('Cannot detect the public IPv4 address; check connectivity to api.ipify.org or checkip.amazonaws.com and retry')


def validate(config):
    if not re.fullmatch(r'[A-Za-z0-9.-]+', config['public_host']):
        raise ValueError('public_host must be a public IPv4 address or domain without a scheme or port')
    ipaddress.IPv4Address(config.get('bind', '0.0.0.0'))
    frontend = config['frontend']
    if not frontend.get('repo') or not frontend.get('ref'):
        raise ValueError('frontend.repo and frontend.ref are required')
    timeout = config.get('backend_ready_timeout', 600)
    if type(timeout) is not int or timeout < 1:
        raise ValueError('backend_ready_timeout must be a positive integer in seconds')
    if not config['shards']:
        raise ValueError('At least one shard is required')
    ports = set()
    chains = set()
    for shard in config['shards']:
        if not isinstance(shard['id'], int) or shard['id'] <= 0 or shard['id'] in chains:
            raise ValueError('Shard IDs must be unique positive integer Chain IDs')
        chains.add(shard['id'])
        rpc = urlsplit(shard['rpc_url'])
        if rpc.scheme not in ('http', 'https') or not rpc.hostname or rpc.username or rpc.password:
            raise ValueError(f'{shard["id"]}: rpc_url must be an HTTP(S) URL without a username or password')
        if rpc.hostname in ('localhost', '127.0.0.1') and (rpc.scheme != 'http' or rpc.path not in ('', '/') or rpc.query):
            raise ValueError('Loopback RPC forwarding only supports http://127.0.0.1:<port>')
        for key in ('api_port', 'web_port', 'public_port', 'relay_port'):
            if key == 'relay_port' and rpc.hostname not in ('localhost', '127.0.0.1'):
                continue
            port = shard[key]
            if not isinstance(port, int) or not 1 <= port <= 65535 or port in ports:
                raise ValueError(f'{shard["id"]}: {key} port is invalid or duplicated')
            ports.add(port)
        if not isinstance(shard['check_block'], int) or shard['check_block'] < 0:
            raise ValueError('check_block must be a nonnegative integer')


# 2. Source and images: reuse resources and track image ownership to preserve shared images during uninstall.
def repository(path, url, ref):
    if not path.exists():
        with tempfile.TemporaryDirectory(prefix='.clone-', dir=path.parent) as temporary:
            checkout = Path(temporary) / 'source'
            run('git', 'clone', '--no-checkout', url, checkout)
            run('git', '-C', checkout, 'checkout', '--detach', ref)
            checkout.rename(path)
    origin = run('git', '-C', path, 'remote', 'get-url', 'origin', capture=True)
    if origin.removesuffix('.git') != url.removesuffix('.git'):
        raise ValueError(f'{path}: origin does not match the configuration')
    if run('git', '-C', path, 'status', '--porcelain', '--untracked-files=no', capture=True):
        raise ValueError(f'{path}: source has local changes; resolve them first')
    revision = run('git', '-C', path, 'rev-parse', 'HEAD', capture=True)
    target = run('git', '-C', path, 'rev-parse', '--verify', ref + '^{commit}', capture=True)
    if revision != target:
        raise ValueError(f'{path}: current commit does not match configured ref {ref}; switch versions manually')
    return revision


def image_id(image):
    result = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image],
                            capture_output=True, text=True)
    if result.returncode == 0:
        return result.stdout.strip()
    if 'No such image:' in result.stderr or 'No such object:' in result.stderr:
        return None
    raise ValueError(f'Cannot inspect Docker image {image}: {result.stderr.strip()}')


def image_records():
    return json.loads(IMAGE_RECORD.read_text()) if IMAGE_RECORD.is_file() else {}


def register_image(network, image, previous_id):
    records = image_records()
    if previous_id is None:
        installed_id = image_id(image)
        if installed_id is None:
            raise ValueError(f'Cannot find the newly installed image {image}')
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
        log(f'Pulling image: {image}', network=network)
        run('docker', 'pull', image)
    register_image(network, image, previous_id)


def prepare_backend(network, config):
    version = config.get('backend_version', DEFAULT_BACKEND_VERSION)
    if not re.fullmatch(r'v?\d+\.\d+\.\d+', version):
        raise ValueError('backend_version must be a stable release version, such as v9.0.2')
    version = 'v' + version.lstrip('v')
    image = 'ghcr.io/blockscout/blockscout:' + version[1:]
    try:
        ensure_image(network, image)
    except subprocess.CalledProcessError:
        raise ValueError(f'Cannot pull backend image {image}; check the registry or configure an available version') from None
    revision = repository(BACKEND, OFFICIAL, version)
    for relative in ('docker-compose/geth.yml', 'docker-compose/services/backend.yml', 'docker-compose/services/db.yml'):
        if not (BACKEND / relative).is_file():
            raise ValueError(f'The official release is missing {relative}; adapt the template')
    return version, revision


# 3. Configuration and startup: isolate paths, Compose projects, and databases by network and shard.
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
    # Access external RPC directly; only loopback RPC requires detecting the host Docker bridge address.
    if not any(urlsplit(shard['rpc_url']).hostname in ('localhost', '127.0.0.1') for shard in config['shards']):
        return ''
    gateway = config.get('rpc_gateway')
    if not gateway:
        if not shutil.which('ip'):
            raise ValueError('Local RPC forwarding requires the ip command; install iproute2 or set rpc_gateway in the network configuration. External RPC does not require this tool')
        interfaces = json.loads(run('ip', '-j', '-4', 'addr', 'show', 'dev', 'docker0', capture=True))
        gateway = next((address['local'] for interface in interfaces for address in interface['addr_info'] if address['family'] == 'inet'), '')
    ipaddress.IPv4Address(gateway)
    return gateway


def generate_backend(network, config, version, gateway):
    # All shards share one YAML file; shard-specific values go in separate env files.
    write(BACKEND / 'docker-compose/qkc-shard.yml', (ROOT / 'templates/qkc-shard.yml').read_text())
    for shard in config['shards']:
        rpc = urlsplit(shard['rpc_url'])
        relay = rpc.hostname in ('localhost', '127.0.0.1')
        shard['use_relay'] = relay
        shard['effective_rpc_url'] = f'http://{gateway}:{shard["relay_port"]}' if relay else shard['rpc_url']
        data = postgres_path(network, shard)
        source = backend_env(network, shard)
        if source.exists():
            # Reuse database passwords and secrets on redeployment; existing databases must keep their original credentials.
            old = read_env(source)
            if old.get('PG_DATA') != str(data) or not old.get('DB_PASSWORD') or not old.get('SECRET_KEY_BASE'):
                raise ValueError(f'{source}: data directory or credentials do not match the existing deployment')
            password, secret = old['DB_PASSWORD'], old['SECRET_KEY_BASE']
        else:
            if data.exists() and any(data.iterdir()):
                raise ValueError(f'{shard["id"]}: database exists but its original credentials are missing')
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
    # Each network shares one Caddy instance; each public_port routes to its shard frontend and backend.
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
        log('Building the frontend image shared by all shards; Buildx output follows', network=network)
        run('bash', ROOT / 'scripts/ensure-tools.sh', 'buildx')
        run('docker', 'buildx', 'build', '--load', '--progress=plain', '--build-arg',
            f'GIT_COMMIT_SHA={revision}', '-t', image, FRONTEND)
    else:
        log(f'Reusing frontend image: {image}', network=network)
    register_image(network, image, previous_id)
    return image, revision


def up(network, directory, config, manifest):
    # Startup step 1: validate configuration and existing resources to avoid taking over other deployments or mixing shard data.
    log('Deployment 1/5: checking configuration and existing resources', network=network, section=True)
    validate(config)
    if manifest and manifest['phase'] == 'uninstalling':
        raise ValueError(f'The previous uninstall is incomplete; run ./deploy.sh {network} uninstall before starting again')
    if manifest is None:
        projects = [backend_project(network, shard) for shard in config['shards']] + [f'qkc-{network}-web']
        for project in projects:
            if any(project_resources(project, resource) for resource in ('container', 'volume', 'network')):
                raise ValueError(f'{project}: resources belong to another deployment and cannot be taken over')
        manifest = {}
    else:
        old_ids = {shard['id'] for shard in manifest['config']['shards']}
        if old_ids != {shard['id'] for shard in config['shards']}:
            raise ValueError('The shard set differs from the existing deployment; use a separate network name or uninstall the original deployment first')

    manifest.update(phase='preparing', config=config)
    save(directory / 'manifest.json', manifest)

    # Startup step 2: prepare the backend image and source, shared YAML, and shard env files.
    log('Deployment 2/5: preparing backend image, source, and shard configuration', network=network, section=True)
    version, backend_sha = prepare_backend(network, config)
    log(f'Backend version {version}, source commit {backend_sha}', network=network)
    gateway = gateway_address(config)
    generate_backend(network, config, version, gateway)
    manifest.update(phase='backend-starting', backend_version=version, backend_sha=backend_sha)
    save(directory / 'manifest.json', manifest)
    # Startup step 3: verify each shard RPC Chain ID and start its database and indexing backend.
    log('Deployment 3/5: starting backends for each shard', network=network, section=True)
    for shard in config['shards']:
        log('Preparing backend services and dependency images', network=network, shard=shard, section=True)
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
        log('Verifying RPC Chain ID; verification container output follows', network=network, shard=shard)
        backend_command(network, shard, '--profile', 'tools', 'run', '--rm', '--no-deps', '--pull', 'never', 'rpc-check')
        log('Starting the database, Redis, and backend; Compose output follows', network=network, shard=shard)
        backend_command(network, shard, 'up', '-d', '--pull', 'never', 'backend')

    # Startup step 4: wait for every shard verification block to match RPC before deploying the frontend.
    log('Deployment 4/5: waiting for backend indexing and verifying blocks', network=network, section=True)
    deadline = time.monotonic() + config.get('backend_ready_timeout', 600)
    for shard in config['shards']:
        log(f'Waiting for block {shard["check_block"]} to be indexed', network=network, shard=shard)
        wait_for_backend(network, shard, deadline)
    manifest['phase'] = 'backend-ready'
    save(directory / 'manifest.json', manifest)

    # Startup step 5: build or reuse the frontend image, generate proxy configuration, start the website, and print URLs.
    log('Deployment 5/5: preparing the frontend image and starting the website and proxy', network=network, section=True)
    image, revision = prepare_frontend(network, config)
    log(f'Frontend source commit {revision}', network=network)
    ensure_image(network, PROXY_IMAGE)
    generate_web(network, directory, config, image)
    manifest.update(frontend_image=image, frontend_sha=revision)
    save(directory / 'manifest.json', manifest)
    web_command(directory, 'config', '--quiet')
    log('Starting all frontends and Caddy; Compose output follows', network=network)
    web_command(directory, 'up', '-d', '--pull', 'never')
    wait_for_web(network, config)
    manifest['phase'] = 'started'
    save(directory / 'manifest.json', manifest)
    status(network, directory, config)
    log('Deployment complete: backend, proxied API, and website checks passed', network=network, section=True)
    for shard in config['shards']:
        log(public_url(config, shard), network=network, shard=shard)


# 4. Status and verification: compare blocks at the same height using RPC and the explorer API.
def status(network, directory, config):
    for shard in config['shards']:
        if backend_env(network, shard).exists():
            log('Backend container status', network=network, shard=shard, section=True)
            backend_command(network, shard, '--profile', 'relay', 'ps', '-a')
    if (directory / 'web/compose.json').exists():
        log('All frontend and Caddy container statuses', network=network, section=True)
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
        raise ValueError(f'{shard["id"]}: RPC does not yet have verification block {shard["check_block"]}')
    return block


def check_block(origin, shard, block):
    # Verify block hash, height, and transaction count together.
    url = f'{origin}/api/v2/blocks/{shard["check_block"]}'
    result = json.loads(get(url, timeout=5))
    if (result['hash'].lower() != block['hash'].lower()
            or int(result['height']) != int(block['number'], 16)
            or int(result['transactions_count']) != len(block['transactions'])):
        raise ValueError('Block height, hash, or transaction count does not match')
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
            log(f'Block {shard["check_block"]} verified, hash {block_hash}', network=network, shard=shard)
            return
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
            if time.monotonic() >= deadline:
                raise ValueError(f'{shard["id"]}: Timed out waiting for the backend: {error}. Fix the issue and rerun the startup command') from None
            if time.monotonic() >= next_report:
                log(f'Still waiting for block {shard["check_block"]}; latest check: {error}', network=network, shard=shard)
                next_report = time.monotonic() + 30
            time.sleep(3)


def wait_for_web(network, config):
    bind = config.get('bind', '0.0.0.0')
    host = '127.0.0.1' if bind == '0.0.0.0' else bind
    deadline = time.monotonic() + 180
    for shard in config['shards']:
        log('Waiting for the proxied API and website', network=network, shard=shard)
        block = rpc_block(network, shard)
        while True:
            try:
                origin = f'http://{host}:{shard["public_port"]}'
                check_block(origin, shard, block)
                if b'<html' not in get(f'{origin}/block/{shard["check_block"]}', timeout=5).lower():
                    raise ValueError('The frontend did not return HTML')
                log('Proxied API and website checks passed', network=network, shard=shard)
                break
            except (OSError, ValueError, KeyError, TypeError) as error:
                if time.monotonic() >= deadline:
                    raise ValueError(f'{shard["id"]}: Website startup verification timed out: {error}. Run ./deploy.sh {network} logs to investigate, then retry') from None
                time.sleep(3)


def domain_urls(config, domains):
    domains = [domain.lower().rstrip('.') for domain in domains]
    for domain in domains:
        labels = domain.split('.')
        if (len(domain) > 253 or len(labels) < 2 or labels[-1].isdigit()
                or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)):
            raise ValueError(f'Invalid domain: {domain}; provide only a domain without a scheme, port, or path')
    shards = config['shards']
    if len(domains) == len(shards) and len(set(domains)) == len(domains):
        return {str(shard['id']): f'https://{domain}' for shard, domain in zip(shards, domains)}
    if len(domains) == 1:
        return {str(shard['id']): f'https://{domains[0]}:{shard["public_port"]}' for shard in shards}
    raise ValueError('Provide one shared domain or a distinct domain for each shard in configuration order')


def update_domain(network, directory, manifest, urls):
    if manifest['phase'] == 'uninstalling':
        raise ValueError('The previous uninstall is incomplete; finish it first')
    if not manifest.get('frontend_image') or not (directory / 'web/compose.json').is_file():
        raise ValueError('The frontend is not deployed; run the startup command first')

    log('Domain update 1/3: saving shard HTTPS URLs and frontend configuration', network=network, section=True)
    config = dict(manifest['config'], public_urls=urls)
    manifest.update(config=config, phase='frontend-updating')
    save(directory / 'manifest.json', manifest)
    generate_web(network, directory, config, manifest['frontend_image'])

    log('Domain update 2/3: recreating frontend containers while backends and databases keep running', network=network, section=True)
    services = [f'web-{shard["id"]}' for shard in config['shards']]
    web_command(directory, 'config', '--quiet')
    web_command(directory, 'up', '-d', '--no-deps', '--force-recreate', '--pull', 'never', *services)

    log('Domain update 3/3: verifying local entry points and printing URLs', network=network, section=True)
    wait_for_web(network, config)
    manifest['phase'] = 'started'
    save(directory / 'manifest.json', manifest)
    for shard in config['shards']:
        log(public_url(config, shard), network=network, shard=shard)


def check(config, network, public):
    log(f'Verifying: {"public API and website" if public else "backend API"}', network=network, section=True)
    failures = []
    for shard in config['shards']:
        try:
            block = rpc_block(network, shard)
            origin = (public_url(config, shard) if public
                      else f'http://127.0.0.1:{shard["api_port"]}')
            block_hash = check_block(origin, shard, block)
            if public and b'<html' not in get(f'{origin}/block/{shard["check_block"]}').lower():
                raise ValueError('The frontend did not return HTML')
            log(f'{"Public API and HTML" if public else "API"} checks passed, block {shard["check_block"]}, hash {block_hash}', network=network, shard=shard)
        except (ValueError, KeyError, OSError, subprocess.CalledProcessError, TypeError) as error:
            failures.append(str(shard['id']))
            log(f'Verification failed: {error}', network=network, shard=shard, error=True)
    if failures:
        raise ValueError('Failed shards: ' + ', '.join(failures))


# 5. Uninstall: operate only on the deployment directory and resources registered to the current network.
def remove_tree(path):
    if not path.exists() and not path.is_symlink():
        return
    if path.resolve() != path or not path.is_relative_to(WORK):
        raise ValueError(f'Refusing to delete a path outside the deployment directory or through a symbolic link: {path}')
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
            log(f'Image is still referenced by containers; keeping {image}', network=network)
            continue
        else:
            run('docker', 'image', 'rm', image)
            del records[image]
        save(IMAGE_RECORD, records)
    if not records:
        IMAGE_RECORD.unlink(missing_ok=True)


def uninstall(network, directory, config):
    save(directory / 'manifest.json', {'phase': 'uninstalling', 'config': config})
    # Uninstall step 1: remove this network containers, networks, and volumes by Compose project.
    log('Uninstall 1/4: removing containers, networks, and volumes', network=network, section=True)
    projects = [f'qkc-{network}-web'] + [backend_project(network, shard) for shard in config['shards']]
    for project in projects:
        log(f'Cleaning up Compose project: {project}', network=network)
        for resource, flags in (('container', ['-f']), ('network', []), ('volume', [])):
            ids = project_resources(project, resource)
            if ids:
                run('docker', resource, 'rm', *flags, *ids)

    # Uninstall step 2: delete shard databases and generated env files.
    log('Uninstall 2/4: deleting databases and shard configuration', network=network, section=True)
    for shard in config['shards']:
        log('Deleting database directory', network=network, shard=shard)
        remove_tree(postgres_path(network, shard))
    remove_tree(WORK / 'data' / network)
    envs = BACKEND / 'docker-compose/qkc-env'
    remove_tree(envs / network)
    # Uninstall step 3: remove managed images no longer shared and this network deployment records.
    log('Uninstall 3/4: removing managed images and deployment records', network=network, section=True)
    remove_images(network)
    remove_tree(directory)

    # Uninstall step 4: remove shared configuration and empty directories after the last network is uninstalled.
    log('Uninstall 4/4: removing unused shared configuration and empty directories', network=network, section=True)
    if not any((WORK / 'deployments').glob('*/manifest.json')):
        (BACKEND / 'docker-compose/qkc-shard.yml').unlink(missing_ok=True)
    for parent in (envs, WORK / 'deployments', WORK / 'data'):
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    log('Uninstall complete', network=network, section=True)


def uninstall_all():
    for directory in (WORK / 'deployments').glob('*'):
        if directory.is_dir() and not (directory / 'manifest.json').is_file():
            raise ValueError(f'{directory}: deployment records are missing; restore manifest.json manually before uninstalling')
    for directory in (BACKEND / 'docker-compose/qkc-env').glob('*'):
        if directory.is_dir() and not (WORK / 'deployments' / directory.name / 'manifest.json').is_file():
            raise ValueError(f'{directory.name}: shard env files exist but deployment records are missing; restore manifest.json manually before uninstalling')
    log('Full uninstall 1/3: uninstalling all registered networks', section=True)
    for path in sorted((WORK / 'deployments').glob('*/manifest.json')):
        manifest = json.loads(path.read_text())
        uninstall(path.parent.name, path.parent, manifest['config'])

    log('Full uninstall 2/3: removing remaining managed images', section=True)
    networks = {network for record in image_records().values() for network in record['networks']}
    for network in sorted(networks):
        remove_images(network)

    log('Full uninstall 3/3: deleting qkc/, including downloaded backend and frontend Git repositories', section=True)
    remove_tree(WORK)
    log('Full uninstall complete; system software and the deployment scripts repository are preserved', section=True)


# Command entry point: check host prerequisites, then dispatch by action.
def main():
    # Entry step 1: parse the command and resolve the network name and configuration file.
    parser = argparse.ArgumentParser(description='Deploy or uninstall the QKC block explorer')
    parser.add_argument('network', help='Network name; use uninstall to remove all networks and downloaded source')
    parser.add_argument('action', nargs='?', default='up', choices=['up', 'uninstall', 'status', 'logs', 'check', 'down', 'domain'])
    parser.add_argument('--public', action='store_true')
    parser.add_argument('--domain', nargs='+', help='For the domain command: one shared domain keeps shard ports; multiple domains use HTTPS 443 in shard order')
    args = parser.parse_args()
    network = args.network
    full_uninstall = network == 'uninstall'
    if full_uninstall and (args.action != 'up' or args.public or args.domain):
        parser.error('Use ./deploy.sh uninstall for a full uninstall, without additional arguments')
    if (args.action == 'domain') != bool(args.domain):
        parser.error('To update domains, use ./deploy.sh <network> domain --domain <domain>')
    action = 'uninstall' if full_uninstall else args.action
    if not re.fullmatch(r'[a-z][a-z0-9-]*', network):
        raise ValueError('Invalid network name')
    source = ROOT / 'networks' / f'{network}.local.json'
    if not source.is_file():
        source = ROOT / 'networks' / f'{network}.json'
    if action == 'up' and not source.is_file():
        raise ValueError(f'Network configuration not found: networks/{network}.json')
    if action == 'uninstall' and not WORK.exists():
        log('No deployment resources to clean up')
        return

    # Entry step 2: check tools and acquire a lock to prevent concurrent changes to deployment resources.
    log(f'Running command: {action}; checking host prerequisites', network='all networks' if full_uninstall else network, section=True)
    mode = 'base' if action == 'up' else ('uninstall' if action == 'uninstall' else 'runtime')
    run('bash', ROOT / 'scripts/ensure-tools.sh', mode)
    directory = WORK / 'deployments' / network
    lock = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if full_uninstall:
            uninstall_all()
            return
        # Entry step 3: read local deployment records and execute startup, uninstall, status, or verification commands.
        manifest_path = directory / 'manifest.json'
        manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else None
        if args.action == 'up':
            log(f'Reading network configuration: {source.name}', network=network)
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
                raise ValueError(f'{network}: deployment records are missing; restore manifest.json manually before uninstalling')
            remove_images(network)
            log('No registered deployment; managed image cleanup complete', network=network)
        elif manifest is None:
            raise ValueError(f'{network} has no registered deployment; run the startup command first')
        elif args.action == 'uninstall':
            uninstall(network, directory, manifest['config'])
        elif args.action == 'status':
            log('Deployment phase: ' + manifest['phase'], network=network)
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
    """Show project logs, or stop services while preserving databases and deployment configuration."""
    operation = 'Showing the last 100 log lines' if action == 'logs' else 'Stopping services while preserving data'
    log(operation, network=network, section=True)
    failures = []
    if (directory / 'web/compose.json').exists():
        try:
            log(f'Frontend and Caddy: {operation}', network=network, section=True)
            web_command(directory, *(['logs', '--tail', '100'] if action == 'logs' else ['down']))
        except subprocess.CalledProcessError:
            failures.append('web')
    for shard in config['shards']:
        if backend_env(network, shard).exists():
            try:
                log(f'Backend: {operation}', network=network, shard=shard, section=True)
                command = ('--profile', 'relay', 'logs', '--tail', '100') if action == 'logs' else (
                    '--profile', 'relay', '--profile', 'tools', 'down')
                backend_command(network, shard, *command)
            except subprocess.CalledProcessError:
                failures.append(str(shard['id']))
    if failures:
        raise ValueError('Projects with failed commands: ' + ', '.join(failures))
    log('Log output complete' if action == 'logs' else 'Services stopped; data and configuration preserved', network=network, section=True)


if __name__ == '__main__':
    os.umask(0o077)
    try:
        main()
    except subprocess.CalledProcessError as error:
        print(f'External command failed (exit code {error.returncode}). Fix the issue and rerun the original command.', file=sys.stderr)
        sys.exit(1)
    except PermissionError as error:
        print(f'Permission denied: {error}. Rerun the same command manually with sudo.', file=sys.stderr)
        sys.exit(1)
    except (ValueError, KeyError, OSError) as error:
        print(f'Deployment failed: {error}', file=sys.stderr)
        sys.exit(1)
