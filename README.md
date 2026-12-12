# DisasterMan
Backup and recovery manager tool for Docker Swarm powered by
[rdiff-backup](https://www.nongnu.org/rdiff-backup/) for incremental copies and
a built-in custom web administration panel focused on Docker Swarm nodes, named volumes, and hot restores.

## Pull Architecture & Security Model
DisasterMan uses a **Pull architecture** where the central _server_ automatically discovers active
_agent_ replicas across the Docker Swarm cluster (via Swarm's internal `tasks.<service>` DNS) and
pulls incremental backups from each node over an encrypted overlay network and SSH:

- **Zero server credentials on agents:** Agent containers hold only the server's SSH _public_ key
  (`server_ssh_pub`) and their own SSH host key (`agent_ssh_host_key`). Even if a worker node or
  agent container is compromised, it cannot connect to the backup server, view backups of other
  nodes, or modify/delete backup history.
- **No incoming SSH on the server (pure pull mode):** When no legacy push secrets are mounted, the
  server does not start `sshd` at all and runs the DisasterMan web panel and the pull scheduler as the
  unprivileged `disasterman` user whenever volume permissions allow.
- **Restricted agents with opt-out hot restore (`ALLOW_HOT_RESTORE=true`):** Each agent runs a
  hardened `sshd` on port `2222` and enforces a forced-command wrapper
  (`/usr/local/bin/disasterman-ssh-command.sh`) that allows only `node-info` metadata (including
  active named volumes and sizes), `rdiff-backup --server --restrict-read-only /volumes` for pull
  backups, and `rdiff-backup --server --restrict /volumes` for hot restores. All shell access,
  SFTP, and forwarding are disabled. For sensitive nodes that must remain strictly read-only, set
  `ALLOW_HOT_RESTORE=false` and mount `/var/lib/docker/volumes:/volumes:ro`.
- **Zero-secret auto-pairing by default (`AUTO_PAIRING=true`):** No Docker Swarm secrets are required
  to deploy. On first boot the server generates its own unique ed25519 SSH keypair inside its
  persistent volume and serves only its **public** key on internal port `8081` (not published;
  reachable only inside the encrypted `backups` overlay network, optionally protected with
  `CLUSTER_TOKEN`). Agents periodically sync that public key (`SERVER_PUBKEY_SYNC_INTERVAL=60`),
  so **moving or recreating the server node automatically re-pairs all running agents** without
  restarting them, and **reinstalling or recreating a worker node with the same hostname**
  reconnects and continues its `/backups/<NODE_NAME>` history seamlessly.
- **Optional strict Docker secrets mode (`AUTO_PAIRING=false`):** If you mount `server_ssh_key`,
  `server_ssh_pub`, `agent_ssh_host_key`, and `agent_known_hosts`, DisasterMan automatically uses
  them with `StrictHostKeyChecking=yes` and `HostKeyAlias=disasterman-agent`.
- **Preserved backup layout:** Backups are stored under `/backups/<NODE_NAME>` with anonymous
  64-hex-character Docker volumes excluded, maintaining full incremental history compatibility with
  existing `rdiff-backup` repositories.

The _server_ container exposes the built-in DisasterMan web panel on port `8080` (with Swarm cluster overview, node & volume explorer by date, file revision history, archive downloads, guided hot restore for single volumes or full nodes, live job tracking, user & role management, retention/purge policies, SMTP notifications, and audit log). By default, pull backups run once per day at `04:00 UTC` (`0 4 * * *`).

# For Docker Swarm
This project is designed for Docker Swarm mode and is not supported on other orchestrators.

# NOT for `docker-compose`
Do not deploy this stack with `docker-compose`. DisasterMan backs up all named volumes in
`/var/lib/docker/volumes` from every node where the agent runs to the node running the server.
Running both the server and the agent on the same host with `docker-compose` would back up the
`backups` volume recursively and fill the disk.

# Quick Start (Zero-Secret Pull Mode — Recommended)

## 1. Label the backup server node
Label the Swarm node that will host the backup server so the agent is never scheduled on it:
```bash
docker node update --label-add backups=server <server-node-name>
```

## 2. Deploy the stack (no secrets required)
```bash
git clone https://github.com/QbitArtifacts/disasterman
cd disasterman
# Optionally set ADMIN_PASSWORD (and CLUSTER_TOKEN) in stack.yml
docker stack deploy -c stack.yml disasterman
```

If `ADMIN_PASSWORD` is left unset, DisasterMan generates a strong random password on first boot,
saves it in `/etc/rdiffweb/.admin_password` (persisted in the `web` volume), and prints it once in
the server container logs (`docker service logs disasterman_disasterman`).

### Resilient to node reinstalls and server relocation
- **Worker node disappears / Docker reinstalled with the same hostname:** The new agent generates a
  fresh SSH host key, fetches the server's public key automatically, and the server continues
  incremental backups into `/backups/<NODE_NAME>` over the encrypted Swarm overlay network.
- **Server node moved to another host (or recreated with a new volume):** The new server generates a
  new SSH keypair and serves its new public key on internal port `8081`; all running agents detect
  the change within `SERVER_PUBKEY_SYNC_INTERVAL` seconds (default `60s`) and atomically update
  their `authorized_keys_pull` without manual restarts.

## Optional: Hardened Mode with Docker Swarm Secrets (`AUTO_PAIRING=false`)
If you prefer pinned static keys and strict SSH host-key checking instead of automatic pairing,
generate dedicated keys outside the repository, store them as Docker Swarm secrets, mount them in
`stack.yml`, and set `AUTO_PAIRING=false`:

```bash
# Create a temporary working directory with restricted permissions
TMP_KEYS="$(mktemp -d)"
chmod 700 "$TMP_KEYS"

# 1. Server SSH client keypair (server authenticates to agents to pull backups)
ssh-keygen -t ed25519 -N "" -C "disasterman-server-pull" -f "$TMP_KEYS/server_ssh_key"

# 2. Agent SSH host keypair (identifies agent replicas to the server)
ssh-keygen -t ed25519 -N "" -C "disasterman-agent-host" -f "$TMP_KEYS/agent_ssh_host_key"

# 3. Build agent_known_hosts using the HostKeyAlias ("disasterman-agent")
printf 'disasterman-agent %s\n' "$(cat "$TMP_KEYS/agent_ssh_host_key.pub")" > "$TMP_KEYS/agent_known_hosts"

# 4. Create Docker Swarm secrets
docker secret create disasterman_server_ssh_key "$TMP_KEYS/server_ssh_key"
docker secret create disasterman_server_ssh_pub "$TMP_KEYS/server_ssh_key.pub"
docker secret create disasterman_agent_ssh_host_key "$TMP_KEYS/agent_ssh_host_key"
docker secret create disasterman_agent_known_hosts "$TMP_KEYS/agent_known_hosts"

# 5. Create a strong admin password secret (without trailing newline)
printf '%s' 'REPLACE_WITH_STRONG_PASSWORD' | docker secret create disasterman_admin_password -

# Optional: create SMTP password secret if email notifications are enabled
# printf '%s' 'REPLACE_WITH_SMTP_PASSWORD' | docker secret create disasterman_smtp_password -

# 6. Remove temporary key files from disk
rm -rf "$TMP_KEYS"
```

## 3. Build or pin release images
`stack.yml` pins image tags via `${DISASTERMAN_VERSION:-2.0.0}` rather than `:master` or `:latest`.
If building locally or pushing to your registry, tag both images with an explicit version:

```bash
export DISASTERMAN_VERSION=2.0.0
docker build -f server/Dockerfile -t qbitartifacts/disasterman:${DISASTERMAN_VERSION} .
docker build -f agent/Dockerfile -t qbitartifacts/disasterman-agent:${DISASTERMAN_VERSION} .
```

## 4. Deploy the stack
```bash
git clone https://github.com/QbitArtifacts/disasterman
cd disasterman
# Review and adjust stack.yml as needed
docker stack deploy -c stack.yml disasterman
```

# Zero-Downtime Migration from Push (v1.x) to Pull (v2.x)
Existing clusters running the legacy Push architecture can migrate to Pull by updating Docker
images in any order without interrupting scheduled backups or losing `rdiff-backup` history.

Both images default to `BACKUP_MODE=auto`:
- **Only legacy push secrets mounted** → runs in `push` compatibility mode (with a deprecation warning).
- **Both pull and legacy push secrets mounted** → runs in `hybrid` mode: the server accepts legacy
  pushes on port `22` while also pulling from updated agents on port `2222`; hybrid agents skip
  duplicate legacy pushes automatically once a pull succeeds.
- **Only pull secrets mounted** → runs in pure `pull` mode: the server disables incoming `sshd`
  completely and agents hold no server credentials.

## Step 1: Check existing `/backups/<node>` directory names
Before switching `NODE_NAME`, inspect your existing backup directories on the server:
```bash
SERVER_CONTAINER="$(docker ps -q -f name=disasterman_disasterman)"
docker exec "$SERVER_CONTAINER" ls -la /backups
```
`stack.yml` sets `NODE_NAME={{.Node.Hostname}}` so each node has a stable directory name across
container recreations. If your v1.x deployment did not set `NODE_NAME` and stored backups under an
older hostname or container ID, either:
- Rename the existing directory on the server volume (`/backups/<old-name>` → `/backups/<swarm-node-hostname>`)
  during a quiet window so `rdiff-backup` continues the exact same incremental history, **or**
- Keep the previous `NODE_NAME` value on that node.

## Step 2: Create the new Pull Docker Swarm secrets
Generate and create the 4 pull secrets (`disasterman_server_ssh_key`, `disasterman_server_ssh_pub`,
`disasterman_agent_ssh_host_key`, `disasterman_agent_known_hosts`) using the commands in
[Prerequisites & Fresh Installation](#2-generate-runtime-ssh-keys-and-docker-swarm-secrets).
Leave your existing v1.x push secrets intact for now.

## Step 3: Deploy in Hybrid mode (zero downtime)
Update `stack.yml` to `DISASTERMAN_VERSION=2.0.0` with **both** the new pull secrets and the
legacy push secrets uncommented (keeping `BACKUP_MODE=auto` on both services), then deploy:
```bash
docker stack deploy -c stack.yml disasterman
```
You can also update the server image and the agent image in separate deploys in either order:
- Updating the **server first** keeps incoming `sshd` active for v1.x push agents.
- Updating the **agent first** keeps legacy push active until pull secrets are mounted.
- Once both services have pull + push secrets mounted, logs will show `HYBRID migration mode`.
  Agents record each successful pull and automatically skip redundant push runs to avoid
  simultaneous duplicate backups.

## Step 4: Verify Pull backups and history continuity
Check the server logs to confirm every worker node was discovered via `tasks.agent` and pulled
cleanly into `/backups/<NODE_NAME>`:
```bash
docker service logs disasterman_disasterman
docker service logs disasterman_agent
```
Open the DisasterMan web panel on port `8080` and verify that the new pull increment appears seamlessly in each node's existing history.

## Step 5: Switch to Pure Pull mode and remove legacy Push secrets
1. In `stack.yml`, comment out or remove all legacy push secrets and env vars
   (`agent_ssh_key`, `agent_ssh_pub`, `server_known_hosts`, `server_ssh_host_key`,
   `SSH_AUTHORIZED_KEY_FILE`, `SSH_HOST_KEY_FILE`, `SSH_PRIVATE_KEY_FILE`, `SSH_KNOWN_HOSTS_FILE`).
2. Redeploy the stack:
   ```bash
   docker stack deploy -c stack.yml disasterman
   ```
3. Confirm in `docker service logs disasterman_disasterman` that the server logs:
   `Pure pull mode active: incoming SSH server (sshd) is disabled.`
4. (Optional) To migrate an existing root-owned `/backups` volume to run as the unprivileged
   `disasterman` user, set `CHOWN_ON_START=true` for one deploy, then remove it once ownership is
   updated.
5. Delete the obsolete push secrets from Docker Swarm:
   ```bash
   docker secret rm \
       disasterman_agent_ssh_key \
       disasterman_agent_ssh_pub \
       disasterman_server_known_hosts \
       disasterman_server_ssh_host_key
   ```

# Options
Options are passed via environment variables, Docker Swarm secrets, and
[node labels](https://docs.docker.com/engine/swarm/manage-nodes/).

## Node labels
In `stack.yml`, the server is constrained to `node.labels.backups == server` and the agents
run globally on all other nodes (`node.labels.backups != server`).

## Environment Variables

### Agent
* `BACKUP_MODE` — Mode selection: `auto` (default), `pull`, `hybrid`, or `push`.
* `NODE_NAME` — Stable node name reported to the server and used as the `/backups/<NODE_NAME>` directory (recommended: `{{.Node.Hostname}}`; default: container hostname). Must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`.
* `AGENT_SSH_PORT` — Port for the agent's restricted pull/restore `sshd` (default: `2222`).
* `AGENT_SSH_USER` — SSH user allowed to connect for pull backups and hot restores (default: `root` to read/write arbitrary volume file permissions under `/volumes`; can be set to `disasterman` when volume permissions allow unprivileged access).
* `ALLOW_HOT_RESTORE` — Allow the server to perform hot restores directly into `/volumes` via `rdiff-backup --server --restrict /volumes` (default: `true`). Set to `false` (and mount `/var/lib/docker/volumes:/volumes:ro`) on sensitive read-only nodes.
* `PULL_AUTHORIZED_KEY_FILE` — Path to the server's SSH public key(s) authorized to pull backups (default: `/run/secrets/server_ssh_pub`).
* `AGENT_SSH_HOST_KEY_FILE` — Path to the agent's SSH private host key (default: `/run/secrets/agent_ssh_host_key`). If omitted, a persistent ed25519 key is generated in `AGENT_SSH_HOST_KEYS_DIR` (`/etc/ssh/agent_host_keys`).
* `HYBRID_PUSH_SKIP_WINDOW` — Seconds after a successful pull during which a hybrid agent skips legacy push fallback runs (default: `82800`, 23 hours).
* Legacy push variables (only used in `push` or `hybrid` mode): `SERVER`, `CRON_SCHEDULE`, `SSH_PRIVATE_KEY_FILE`, `SSH_KNOWN_HOSTS_FILE`, `RUN_INITIAL_BACKUP`.

### Server
* `BACKUP_MODE` — Mode selection: `auto` (default), `pull`, `hybrid`, or `push`.
* `CRON_SCHEDULE` — Standard 5-field UTC cron schedule for pull backups (default: `0 4 * * *`, daily at 04:00 UTC).
* `RUN_INITIAL_BACKUP` — Run an initial pull backup asynchronously right after the web panel starts (default: `true`).
* `AGENT_SERVICE` — Swarm service name of the global agent service used for DNS discovery `tasks.<AGENT_SERVICE>` (default: `agent`).
* `AGENT_DISCOVERY_HOST` — Override the DNS name queried to discover agent replicas (default: `tasks.<AGENT_SERVICE>`).
* `AGENT_TARGETS` — Optional comma- or space-separated list of explicit agent hostnames/IPs (bypasses DNS discovery when set).
* `AGENT_SSH_PORT` — SSH port used to connect to agents (default: `2222`).
* `AGENT_SSH_USER` — SSH username used to connect to agents (default: `root`).
* `AGENT_HOST_KEY_ALIAS` — OpenSSH `HostKeyAlias` matched against `agent_known_hosts` for strict host-key verification across dynamic Swarm task IPs (default: `disasterman-agent`).
* `SERVER_SSH_KEY_FILE` — Path to the server's SSH private key for pull mode (default: `/run/secrets/server_ssh_key`).
* `AGENT_KNOWN_HOSTS_FILE` — Path to the `agent_known_hosts` file for strict host-key verification (default: `/run/secrets/agent_known_hosts`).
* `SERVER_RUN_USER` — Runtime user for the web panel and the pull scheduler in pure pull mode: `auto` (default, uses unprivileged `disasterman` whenever `/backups` and `/etc/rdiffweb` are writable by it, otherwise preserves `root` for seamless upgrades), `disasterman`, or `root`.
* `CHOWN_ON_START` — Set to `true` once during migration to update `/backups` and `/etc/rdiffweb` ownership to the unprivileged `disasterman` user (default: `false`).
* `HEADER_NAME` — Header title shown in the web panel UI (default: `DisasterMan`).
* `DEFAULT_THEME` — UI color theme (`default`, `blue`, or `orange`; default: `orange`).
* `EXTERNAL_URL` — Public base URL used when served behind a TLS reverse proxy (e.g. `https://backups.example.com`).
* `ADMIN_USER` — Administrator username created/managed on startup (default: `admin`).
* `ADMIN_PASSWORD_FILE` — Path to the file/secret containing the administrator password (default: `/run/secrets/admin_password`). `ADMIN_PASSWORD` is also accepted as a fallback, or auto-generated and persisted in `/etc/rdiffweb/.admin_password` when `AUTO_PAIRING=true`.
* `LOG_LEVEL` — Logging level (`ERROR`, `WARN`, `INFO`, or `DEBUG`; default: `INFO`).
* `SMTP_HOST`, `SMTP_ENCRYPTION`, `SMTP_FROM`, `SMTP_USERNAME`, `SMTP_PASSWORD_FILE`, `EMAIL_NOTIFICATION_TIME` — Optional default SMTP notification settings (also configurable from the web panel).
* Legacy push/hybrid variables (only used in `push` or `hybrid` mode): `SSH_AUTHORIZED_KEY_FILE`, `SSH_HOST_KEY_FILE`, `SSH_ALLOW_RESTORE`.

# Exposing the Web UI Securely Behind TLS
The server container runs the DisasterMan web panel over plain HTTP on port `8080`. Do not expose port `8080` directly to the internet; place a TLS-terminating reverse proxy (such as Nginx, Traefik, or Caddy) in front of the `disasterman` service:

1. In `stack.yml`, remove the direct `ports:` mapping (when the reverse proxy shares a Docker Swarm overlay network with `disasterman`) or restrict it to loopback (`127.0.0.1:8080:8080` when the proxy runs on the same host).
2. Set `EXTERNAL_URL=https://backups.example.com` on the `disasterman` service so the web panel marks session cookies as `Secure` behind HTTPS.
3. Configure your reverse proxy to forward `Host`, `X-Real-IP`, `X-Forwarded-For`, and `X-Forwarded-Proto`:

```nginx
server {
    listen 443 ssl http2;
    server_name backups.example.com;

    ssl_certificate     /etc/letsencrypt/live/backups.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/backups.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
    }
}
```

If you use Traefik in Docker Swarm, attach the `disasterman` service to your Traefik overlay network, omit `ports:`, and route HTTPS traffic to `loadbalancer.server.port=8080` with `EXTERNAL_URL` set to your public HTTPS domain.

# Backup Process
In Pull mode:
1. The server's pull scheduler (`/usr/local/bin/pull_scheduler.py`) triggers `/usr/local/bin/pull_backups.sh` on startup (unless `RUN_INITIAL_BACKUP=false`) and on every matching UTC `CRON_SCHEDULE` tick.
2. Global and per-node `flock` locks prevent overlapping pull cycles or concurrent writes to the same node directory.
3. The server resolves `tasks.<AGENT_SERVICE>` to discover all active agent replica IPs on the encrypted `backups` overlay network.
4. For each replica, the server queries `node-info` over SSH (with `StrictHostKeyChecking=yes` and `HostKeyAlias=disasterman-agent`), strictly validates `NODE_NAME`, blocks duplicate node names within a cycle, excludes 64-hex-character anonymous Docker volumes, and runs `rdiff-backup` into `/backups/<NODE_NAME>`.
5. On each agent, the forced-command wrapper allows only `node-info` and `rdiff-backup --server --restrict-read-only /volumes`, rejecting all other SSH commands.

# Restore Process

## Web Interface
Open your TLS reverse proxy URL (for example, `https://backups.example.com`; or `http://<server-ip>:8080`
if exposed directly on an internal network), sign in with the `ADMIN_USER` account (default `admin`)
and the password stored in `disasterman_admin_password`, browse the node and volume history, and
download the files or archive you need.

## Console & Hot Restore (Server Container)
DisasterMan includes a built-in inventory and hot-restore engine (`/usr/local/bin/restore_engine.py`)
that discovers active Swarm nodes over SSH, enforces per-node backup/restore locks, protects Docker
internal files (`metadata.db`, `backingFsBlockDev`) and anonymous 64-hex volumes, and supports an
optional `--pre-backup` safety pull before overwriting:

```bash
# Find the running server container on the backup server node
SERVER_CONTAINER="$(docker ps -q -f name=disasterman_disasterman)"

# Note: restore_engine.py auto-detects the server SSH key (/home/disasterman/.ssh/server_key or
# /root/.ssh/server_key) and automatically drops to the unprivileged 'disasterman' user when
# /backups is owned by it. You can also pass `-u disasterman` explicitly to `docker exec`.

# Inspect live Swarm nodes, connectivity, and named volumes
docker exec "$SERVER_CONTAINER" python3 /usr/local/bin/restore_engine.py inventory

# List restore points for a node (or a specific volume)
docker exec "$SERVER_CONTAINER" python3 /usr/local/bin/restore_engine.py restore-points --node <node-hostname> --volume <volume-name>

# Hot-restore a single named volume (same node or cross-node with --target-node) with a safety pre-backup
docker exec "$SERVER_CONTAINER" python3 /usr/local/bin/restore_engine.py restore-volume \
    --source-node <node-hostname> --volume <volume-name> --at 10D --pre-backup

# Hot-restore all named volumes of a node (excluding Docker internals and anonymous volumes)
docker exec "$SERVER_CONTAINER" python3 /usr/local/bin/restore_engine.py restore-node \
    --source-node <node-hostname> --at 10D --pre-backup
```

# Operations & Maintenance

## Rotating SSH Keys (Pull Mode)
Docker Swarm secrets are immutable. To rotate the **server pull client keypair** without downtime:

1. Generate a new ed25519 keypair (`server_ssh_key_v2` / `server_ssh_key_v2.pub`).
2. Create a combined public key file containing both the current and new server public keys, and create a new secret `disasterman_server_ssh_pub_v2`.
3. Update `stack.yml` so `agent` references `disasterman_server_ssh_pub_v2` and redeploy (`docker stack deploy -c stack.yml disasterman`).
4. Create `disasterman_server_ssh_key_v2` with the new private key, update `stack.yml` for `disasterman`, and redeploy.
5. Once pull backups succeed with the new key, create `disasterman_server_ssh_pub_v3` containing only the new public key, update `stack.yml`, redeploy, and remove the old secrets (`docker secret rm ...`).

To rotate the **agent SSH host key**, follow the same staged approach by listing both the old and new `disasterman-agent <pubkey>` lines in `disasterman_agent_known_hosts_v2` on the server before switching `disasterman_agent_ssh_host_key_v2` on the agents, then removing the old host key line once all replicas have rotated.

## Retention Policy
`rdiff-backup` keeps all historical increments indefinitely until pruned. Schedule periodic
pruning on the backup server node (for example, keeping 30 days of increments):

```bash
SERVER_CONTAINER="$(docker ps -q -f name=disasterman_disasterman)"

# Prune increments older than 30 days for every backed-up node
docker exec "$SERVER_CONTAINER" bash -c '
set -euo pipefail
for node_dir in /backups/*; do
    [ -d "$node_dir/rdiff-backup-data" ] || continue
    rdiff-backup --remove-older-than 30D --force "$node_dir"
done
'
```

## Periodic Restore Testing
Verify backup integrity and practice restores on a regular schedule (for example, monthly):

```bash
SERVER_CONTAINER="$(docker ps -q -f name=disasterman_disasterman)"

# 1. Verify rdiff-backup metadata and SHA-1 checksums for a node
docker exec "$SERVER_CONTAINER" rdiff-backup --verify /backups/<node-hostname>

# 2. Perform a test restore of a critical volume into a temporary directory
docker exec "$SERVER_CONTAINER" bash -c '
set -euo pipefail
TEST_DIR="$(mktemp -d /tmp/restore-test.XXXXXX)"
trap "rm -rf \"$TEST_DIR\"" EXIT
rdiff-backup --restore-as-of now /backups/<node-hostname>/<volume-name> "$TEST_DIR/restored"
ls -la "$TEST_DIR/restored"
'
```

# Automated Checks
Run the automated test suite to verify syntax, mode auto-detection (`pull`, `hybrid`, `push`),
restricted read-only SSH forced commands, end-to-end SSH pull discovery/host-key verification,
anonymous volume exclusion, hybrid deduplication, and cron schedule parsing:

```bash
bash tests/test_pull_architecture.sh
```
