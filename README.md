# QKC Explorer Deployment

Deploy and manage a block explorer for an existing QKC network. The included testnet configuration covers eight shards, with Chain IDs 110001–110008. The scripts manage their own containers, data, configuration, images, and downloaded source; users manage host software.

```bash
./deploy.sh testnet
./deploy.sh testnet uninstall
./deploy.sh uninstall
```

## Host prerequisites

The deployment target is Linux; Ubuntu 24.04 is recommended. Requires Python 3.9+, Git, working Docker, and Compose >= 2.24.4. Buildx is required when building the frontend image. Node.js, frontend and backend runtimes, and PostgreSQL run in containers and do not need to be installed on the host.

The scripts only check prerequisites and print manual installation commands for missing tools. They do not install or uninstall system software, start Docker, or elevate privileges automatically. For permission errors, rerun the same command manually with `sudo`.

On a fresh Ubuntu 24.04 host, prepare the environment manually:

```bash
sudo apt-get update
sudo apt-get install -y python3 git ca-certificates docker.io docker-compose-v2 docker-buildx
sudo systemctl start docker
```

If Docker is already installed, keep using its original package source and follow the script output to add missing Compose or Buildx plugins. For the official Docker repository, the package names are `docker-compose-plugin` and `docker-buildx-plugin`.

## Start a network

Confirm that QKC nodes are running and that the Chain IDs, RPC URLs, and ports in `networks/<network>.json` are correct, then start:

```bash
cd qkc-explorer-deploy
./deploy.sh testnet
```

By default, `public_urls` is empty, so each shard's website and browser-facing API use the explorer host's detected public IPv4 address and the shard's `public_port`. Unless reusing saved domain URLs, startup looks up this address through api.ipify.org or checkip.amazonaws.com. If detection fails, check server connectivity and retry. You can also [start with HTTPS domains](#start-with-https-domains).

For host-specific settings, copy `networks/testnet.json` to `networks/testnet.local.json` and edit it. The local file replaces the shared configuration in full and is ignored by Git.

- Set each shard's `rpc_url` to its node's HTTP RPC address, reachable from the explorer containers. The testnet configuration maps Chain IDs 110001–110008 to RPC ports 18545–18552. Nodes and the explorer can run on different machines. If a node on the explorer host only listens on `127.0.0.1`, the scripts start a relay and use the `ip` command to detect the Docker bridge address. Install `iproute2` manually if needed, or specify `rpc_gateway`.
- The backend uses the stable release image and matching source specified by `backend_version`, defaulting to `v9.0.2`. The frontend is fetched from `frontend.repo` at the commit or tag specified by `frontend.ref` and built once for all shards. If an existing checkout has a different version, follow the instructions to switch it manually.
- Startup has five steps: validate configuration → prepare the backend → start each shard → verify blocks → start and verify the website. Logs include the network, shard, and step.
- Each shard first verifies the RPC Chain ID, then compares the height, hash, and transaction count of `check_block`. Adjust the backend timeout with `backend_ready_timeout`, which defaults to 600 seconds.
- After starting the website, the scripts wait up to 180 seconds for the proxied block API and HTML checks to pass before reporting completion. Open the website in a browser to confirm script execution and asset loading.
- For direct HTTP access, allow inbound TCP ports 8101–8108 on the explorer host. After startup, open `http://<explorer-public-ip>:8101/block/30` through `http://<explorer-public-ip>:8108/block/30`, in Chain ID order.

**Startup can be rerun.** It rechecks and reuses existing source, images, databases, and passwords. If fetching, building, or verification fails, fix the cause and rerun the original command.

## Use HTTPS domains

Set up DNS and configure certificates on an external reverse proxy. Forward each shard's entire entry point (including the website, `/api`, and `/socket`) to its HTTP `public_port`. For the testnet example, forward `shard1.example.com` through `shard8.example.com` to ports 8101–8108 respectively.

### Start with HTTPS domains

Copy `networks/testnet.json` to `networks/testnet.local.json` and set its top-level `public_urls` field as shown below, keeping the other fields. Use shard IDs as keys and full HTTPS origins as values.

```json
{
  "public_urls": {
    "110001": "https://shard1.example.com",
    "110002": "https://shard2.example.com",
    "110003": "https://shard3.example.com",
    "110004": "https://shard4.example.com",
    "110005": "https://shard5.example.com",
    "110006": "https://shard6.example.com",
    "110007": "https://shard7.example.com",
    "110008": "https://shard8.example.com"
  }
}
```

Run `./deploy.sh testnet`. The frontends use these URLs for the website, API, and WebSocket from their first start. The initial startup still requires the public IPv4 lookup. Later startups reuse saved URLs and skip the lookup.

### Switch a running deployment to HTTPS domains

For a running deployment, use `domain` to update its saved URLs.

```bash
# Share one domain and keep shard ports; HTTPS listeners must use those ports
./deploy.sh testnet domain --domain explorer.example.com
# Result: https://explorer.example.com:8101 through https://explorer.example.com:8108

# Use one domain per shard on standard HTTPS port 443, in configuration order
./deploy.sh testnet domain --domain shard1.example.com shard2.example.com shard3.example.com shard4.example.com shard5.example.com shard6.example.com shard7.example.com shard8.example.com
# Result: https://shard1.example.com through https://shard8.example.com
```

Provide domain names only, without schemes, ports, or paths. A single domain for a single shard also uses standard HTTPS port 443. The command updates website, API, and WebSocket settings to HTTPS/WSS, saves them in local deployment records, and recreates all frontend containers. There is no need to run `down` first. Backends, databases, internal ports, and Caddy routing remain unchanged, and images are not rebuilt. If the command fails, rerun it.

After startup or a domain change, run `./deploy.sh testnet check --public` to check the API and website through the actual HTTPS domains, then confirm in a browser.

## Switch networks or run several at once

Prepare a separate configuration file for another network, such as `networks/mainnet.json`, then use the same commands:

```bash
./deploy.sh testnet uninstall
./deploy.sh mainnet
```

Multiple networks can run simultaneously. Containers, databases, and configuration are isolated by network. Assign distinct `api_port`, `web_port`, `public_port`, and, when enabled, `relay_port` values across networks. Port conflicts appear as Docker startup errors or website verification failures; update the ports manually and retry. External RPC ports are not subject to this restriction.

Source checkouts are shared, so using the same frontend and backend versions across networks is recommended. To change the shard set of an existing deployment, uninstall that network before starting it again.

## Uninstall options

```bash
./deploy.sh testnet uninstall  # Remove one network; keep downloaded source
./deploy.sh uninstall         # Remove all networks and all of qkc/, including downloaded source
```

Both options remove the corresponding containers, Compose networks, volumes, databases, generated env files, website configuration, and deployment records. Images newly pulled or built by the scripts are removed when no other network or container references them; preexisting images are preserved. Uninstalling one network preserves other networks.

A full uninstall cleans up all networks using deployment records and deletes the downloaded frontend and backend Git repositories. Keep the records under `qkc/deployments/`; if records are missing, the scripts ask you to restore them manually rather than searching for and taking over resources. The deployment scripts repository, manual configuration in `networks/`, system software, QKC nodes, and shared Docker build cache are preserved. No global `prune` is performed.

Deleting database files may require root permissions. If prompted about permissions, rerun the uninstall with `sudo`. Interrupted uninstalls can be rerun. Startup is refused until uninstall completes, preventing partially deleted data from being treated as a valid deployment.

## Local files

```text
qkc/
  blockscout/                       Official backend Git checkout
    docker-compose/qkc-shard.yml    Shared override generated by this repository
    docker-compose/qkc-env/testnet/ Shard env files and database credentials
  modernized-qkc-frontend/           Frontend fork Git checkout
  deployments/testnet/              Deployment records, frontend env files, and Caddy configuration
  data/testnet/                     PostgreSQL data for each shard
```

`qkc/` is ignored by Git. The shared YAML does not change with the number of shards; shard settings are supplied through separate env files. Before migrating a manual deployment, back up databases and credentials separately. The scripts do not automatically take over Docker projects with matching names.

## Inspect a deployment

```bash
./deploy.sh testnet status
./deploy.sh testnet logs
./deploy.sh testnet check
./deploy.sh testnet check --public
```

`check` compares backend blocks with node RPC. `check --public` also checks the proxied block API and website HTML. Open the website in an external browser to confirm that it loads data correctly. To stop services temporarily while preserving the entire deployment, run `./deploy.sh testnet down`, then resume with the startup command.
