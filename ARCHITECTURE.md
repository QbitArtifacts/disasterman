# DisasterMan Architecture & Operations Guide

This document covers the internal architecture, security model, configuration reference, migration path, and operations for DisasterMan. For a quick overview and installation instructions, see [README.md](README.md).

---

## Pull Architecture & Security Model

DisasterMan uses a **Pull architecture** where the central _server_ automatically discovers active _agent_ replicas across the Docker Swarm cluster (via Swarm's internal `tasks.<service>` DNS) and pulls incremental backups from each node over an encrypted overlay network and SSH:

- **Zero server credentials on agents:** Agent containers hold only the server's SSH _public_ key and their own SSH host key. Even if a worker node or agent container is compromised, it cannot connect to the backup server, view backups of other nodes, or modify/delete backup history.
- **No incoming SSH on the server (pure pull mode):** When no legacy push secrets are mounted, the server does not start `sshd` at all and runs the DisasterMan web panel and the pull scheduler as the unprivileged `disasterman` user whenever volume permissions allow.
- **Restricted agents with opt-out hot restore (`ALLOW_HOT_RESTORE=true`):** Each agent runs a hardened `sshd` on port `2222` and enforces a forced-command wrapper (`/usr/local/bin/disasterman-ssh-command.sh`) that allows only `node-info` metadata (including active named volumes and sizes), `rdiff-backup --server --restrict-read-only /volumes` for pull backups, and `rdiff-backup --server --restrict /volumes` for hot restores. All shell access, SFTP, and forwarding are disabled. For sensitive nodes that must remain strictly read-only, set `ALLOW_HOT_RESTORE=false` and mount `/var/lib/docker/volumes:/volumes:ro`.
- **Zero-secret auto-pairing by default (`AUTO_PAIRING=true`):** No Docker Swarm secrets are required to deploy. On first boot the server generates its own unique ed25519 SSH keypair inside its persistent volume and serves only its **public** key on internal port `8081` (not published; reachable only inside the encrypted `backups` overlay network, optionally protected with `CLUSTER_TOKEN`). Agents periodically sync that public key (`SERVER_PUBKEY_SYNC_INTERVAL=60`), so:
  - **Moving or recreating the server node** automatically re-pairs all running agents without restarting them.
  - **Reinstalling or recreating a worker node with the same hostname** reconnects and continues its `/backups/<NODE_NAME>` history seamlessly.
- **Optional strict Docker secrets mode (`AUTO_PAIRING=false`):** If you mount `server_ssh_key`, `server_ssh_pub`, `agent_ssh_host_key`, and `agent_known_hosts`, DisasterMan automatically uses them with `StrictHostKeyChecking=yes` and `HostKeyAlias=disasterman-agent`.
- **Preserved backup layout:** Backups are stored under `/backups/<NODE_NAME>` with anonymous 64-hex-character Docker volumes excluded, maintaining full incremental history compatibility with existing `rdiff-backup` repositories.

---

## Backup Process

In Pull mode:
1. The server's pull scheduler (`/usr/local/bin/pull_scheduler.py`) triggers `/usr/local/bin/pull_backups.sh` on startup (unless `RUN_INITIAL_BACKUP=false`, retrying up to `INITIAL_BACKUP_MAX_RETRIES` times to absorb rolling service updates) and on every matching UTC `CRON_SCHEDULE` tick.
2. Global and per-node `flock` locks prevent overlapping pull cycles or concurrent writes to the same node directory.
3. The server resolves `tasks.<AGENT_SERVICE>` to discover all active agent replica IPs on the encrypted `backups` overlay network.
4. For each replica, the server queries `node-info` over SSH, strictly validates `NODE_NAME`, blocks duplicate node names within a cycle, excludes 64-hex-character anonymous Docker volumes, and runs `rdiff-backup` into `/backups/<NODE_NAME>`.
5. On each agent, the forced-command wrapper allows only `node-info`, `rdiff-backup --server --restrict-read-only /volumes`, and (when `ALLOW_HOT_RESTORE=true`) `rdiff-backup --server --restrict /volumes`, rejecting all other SSH commands.

---

## Building Release Images

`stack.yml` pins image tags via `${DISASTERMAN_VERSION:-2.0.0}` rather than `:master` or `:latest`:

```bash
export DISASTERMAN_VERSION=2.0.0
docker build -f server/Dockerfile -t qbitartifacts/disasterman:${DISASTERMAN_VERSION} .
docker build -f agent/Dockerfile -t qbitartifacts/disasterman-agent:${DISASTERMAN_VERSION} .
```

---

## Optional: Hardened Mode with Docker Swarm Secrets (`AUTO_PAIRING=false`)

If you prefer pinned static keys and strict SSH host-key checking instead of automatic pairing, generate dedicated keys outside the repository, store them as Docker Swarm secrets, mount them in `stack.yml`, and set `AUTO_PAIRING=false`:

```bash
TMP_KEYS="$(mktemp -d)"
chmod 700 "$TMP_KEYS"

# 1. Server SSH client keypair
ssh-keygen -t ed25519 -N "" -C "disasterman-server-pull" -f "$TMP_KEYS/server_ssh_key"

# 2. Agent SSH host keypair
ssh-keygen -t ed25519 -N "" -C "disasterman-agent-host" -f "$TMP_KEYS/agent_ssh_host_key"

# 3. Build agent_known_hosts using the HostKeyAlias ("disasterman-agent")
printf 'disasterman-agent %s\n' "$(cat "$TMP_KEYS/agent_ssh_host_key.pub")" > "$TMP_KEYS/agent_known_hosts"

# 4. Create Docker Swarm secrets
docker secret create disasterman_server_ssh_key "$TMP_KEYS/server_ssh_key"
docker secret create disasterman_server_ssh_pub "$TMP_KEYS/server_ssh_key.pub"
docker secret create disasterman_agent_ssh_host_key "$TMP_KEYS/agent_ssh_host_key"
docker secret create disasterman_agent_known_hosts "$TMP_KEYS/agent_known_hosts"
printf '%s' 'REPLACE_WITH_STRONG_PASSWORD' | docker secret create disasterman_admin_password -

# Optional SMTP password secret
# printf '%s' 'REPLACE_WITH_SMTP_PASSWORD' | docker secret create disasterman_smtp_password -

rm -rf "$TMP_KEYS"
```

---

## Zero-Downtime Migration from Push (v1.x) to Pull (v2.x)

Existing clusters running the legacy Push architecture can migrate to Pull by updating Docker images in any order without interrupting scheduled backups or losing `rdiff-backup` history.

Both images default to `BACKUP_MODE=auto`:
- **No secrets mounted (`AUTO_PAIRING=true`, default)** → runs in zero-secret `pull` mode with automatic public-key sync.
- **Only legacy push secrets mounted** → runs in `push` compatibility mode (with a deprecation warning).
- **Both pull and legacy push secrets mounted** → runs in `hybrid` mode: the server accepts legacy pushes on port `22` while also pulling from updated agents on port `2222`; hybrid agents skip duplicate legacy pushes automatically once a pull succeeds.
- **Only pull secrets mounted** → runs in pure `pull` mode: the server disables incoming `sshd` completely and agents hold no server credentials.

### Checking existing `/backups/<node>` directory names
`stack.yml` sets `NODE_NAME={{.Node.Hostname}}` so each node has a stable directory name across container recreations. If your v1.x deployment did not set `NODE_NAME` and stored backups under an older container ID or hostname, inspect `/backups` on the server container:

```bash
SERVER_CONTAINER="$(docker ps -q -f name=disasterman_disasterman)"
docker exec "$SERVER_CONTAINER" ls -la /backups
```

Rename `/backups/<old-name>` to `/backups/<swarm-node-hostname>` during a quiet window if you want `rdiff-backup` to continue the exact same incremental history under the stable node hostname.

---

## Environment Variables Reference

### Agent
* `BACKUP_MODE` — Mode selection: `auto` (default), `pull`, `hybrid`, or `push`.
* `AUTO_PAIRING` — Automatically sync the server's public key from internal port `PAIRING_PORT` when no static key secret is mounted (default: `true`).
* `SERVER` — Hostname of the server service for auto-pairing or legacy push (default: `disasterman`).
* `PAIRING_PORT` — Internal HTTP port where the server publishes `/server.pub` (default: `8081`).
* `SERVER_PUBKEY_SYNC_INTERVAL` — Seconds between automatic server public-key sync checks (default: `60`).
* `CLUSTER_TOKEN` / `CLUSTER_TOKEN_FILE` — Optional shared token sent as `X-DisasterMan-Token` during auto-pairing.
* `NODE_NAME` — Stable node name reported to the server and used as the `/backups/<NODE_NAME>` directory (recommended: `{{.Node.Hostname}}`; default: container hostname). Must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`.
* `AGENT_SSH_PORT` — Port for the agent's restricted pull/restore `sshd` (default: `2222`).
* `AGENT_SSH_USER` — SSH user allowed to connect for pull backups and hot restores (default: `root`; can be set to `disasterman` when volume permissions allow unprivileged access).
* `ALLOW_HOT_RESTORE` — Allow the server to perform hot restores directly into `/volumes` via `rdiff-backup --server --restrict /volumes` (default: `true`). Set to `false` (and mount `/var/lib/docker/volumes:/volumes:ro`) on read-only nodes.
* `PULL_AUTHORIZED_KEY_FILE` — Static server SSH public key(s) path for strict mode (default: `/run/secrets/server_ssh_pub`).
* `AGENT_SSH_HOST_KEY_FILE` — Agent SSH private host key path (default: `/run/secrets/agent_ssh_host_key`). If omitted, an ed25519 key is generated in `AGENT_SSH_HOST_KEYS_DIR` (`/etc/ssh/agent_host_keys`).
* `HYBRID_PUSH_SKIP_WINDOW` — Seconds after a successful pull during which a hybrid agent skips legacy push fallback runs (default: `82800`).
* Legacy push variables (only in `push` or `hybrid` mode): `CRON_SCHEDULE`, `SSH_PRIVATE_KEY_FILE`, `SSH_KNOWN_HOSTS_FILE`, `RUN_INITIAL_BACKUP`.

### Server
* `BACKUP_MODE` — Mode selection: `auto` (default), `pull`, `hybrid`, or `push`.
* `AUTO_PAIRING` — Auto-generate persistent server SSH keypair, serve `/server.pub` on internal `PAIRING_PORT`, and allow recreated agent host keys over the encrypted overlay network when no static secrets are mounted (default: `true`).
* `PAIRING_PORT` — Internal HTTP port for serving `/server.pub` (default: `8081`; do not publish in `ports:`).
* `CLUSTER_TOKEN` / `CLUSTER_TOKEN_FILE` — Optional shared token required by `/server.pub`.
* `CRON_SCHEDULE` — Standard 5-field UTC cron schedule for pull backups (default: `0 4 * * *`, daily at 04:00 UTC).
* `RUN_INITIAL_BACKUP` — Run an initial pull backup asynchronously right after the web panel starts (default: `true`).
* `INITIAL_BACKUP_MAX_RETRIES` / `INITIAL_BACKUP_RETRY_DELAY` — Retries and delay in seconds for the initial pull cycle during rolling updates (defaults: `5` and `30`).
* `AGENT_SERVICE` — Swarm service name of the global agent service used for DNS discovery `tasks.<AGENT_SERVICE>` (default: `agent`).
* `AGENT_DISCOVERY_HOST` — Override the DNS name queried to discover agent replicas (default: `tasks.<AGENT_SERVICE>`).
* `AGENT_TARGETS` — Optional comma- or space-separated list of explicit agent hostnames/IPs (bypasses DNS discovery when set).
* `AGENT_SSH_PORT` / `AGENT_SSH_USER` — SSH port and username used to connect to agents (defaults: `2222` and `root`).
* `AGENT_HOST_KEY_ALIAS` — OpenSSH `HostKeyAlias` matched against `agent_known_hosts` in strict mode (default: `disasterman-agent`).
* `SERVER_SSH_KEY_FILE` / `AGENT_KNOWN_HOSTS_FILE` — Static key/known_hosts paths for strict mode (defaults: `/run/secrets/server_ssh_key` and `/run/secrets/agent_known_hosts`).
* `SERVER_RUN_USER` — Runtime user for the web panel and pull scheduler in pure pull mode: `auto` (default), `disasterman`, or `root`.
* `CHOWN_ON_START` — Set to `true` once during migration to update `/backups` and `/etc/rdiffweb` ownership to `disasterman` (default: `false`).
* `HEADER_NAME` / `DEFAULT_THEME` — UI header title (default: `DisasterMan`) and color theme (`default`, `blue`, or `orange`; default: `orange`).
* `EXTERNAL_URL` — Public HTTPS base URL when served behind a TLS reverse proxy (e.g. `https://backups.example.com`).
* `ADMIN_USER` — Administrator username (default: `admin`).
* `ADMIN_PASSWORD` / `ADMIN_PASSWORD_FILE` — Administrator password (or path to secret file; default `/run/secrets/admin_password`). Auto-generated and persisted in `/etc/rdiffweb/.admin_password` when omitted with `AUTO_PAIRING=true`.
* `LOG_LEVEL` — Logging level (`ERROR`, `WARN`, `INFO`, or `DEBUG`; default: `INFO`).
* `SMTP_HOST` (or legacy `SMTP_SERVER`), `SMTP_ENCRYPTION`, `SMTP_FROM`, `SMTP_USERNAME`, `SMTP_PASSWORD` / `SMTP_PASSWORD_FILE`, `EMAIL_NOTIFICATION_TIME` — Optional default SMTP notification settings (also configurable from the web panel).
* Legacy push/hybrid variables (only in `push` or `hybrid` mode): `SSH_AUTHORIZED_KEY_FILE`, `SSH_HOST_KEY_FILE`, `SSH_ALLOW_RESTORE`.

---

## Exposing the Web UI Securely Behind TLS

The server container runs the DisasterMan web panel over plain HTTP on port `8080`. Do not expose port `8080` directly to the internet; place a TLS-terminating reverse proxy (Nginx, Traefik, or Caddy) in front of the `disasterman` service:

1. In `stack.yml`, remove the direct `ports:` mapping (when the reverse proxy shares a Swarm overlay network) or bind it to loopback (`127.0.0.1:8080:8080`).
2. Set `EXTERNAL_URL=https://backups.example.com` so the panel marks session cookies as `Secure` behind HTTPS.
3. Forward `Host`, `X-Real-IP`, `X-Forwarded-For`, and `X-Forwarded-Proto`:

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

---

## Console & Hot Restore Engine

Besides the web panel, you can run inventory and hot restores directly from the server container via `/usr/local/bin/restore_engine.py`:

```bash
SERVER_CONTAINER="$(docker ps -q -f name=disasterman_disasterman)"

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

---

## Operations & Maintenance

### Rotating SSH Keys (Strict Secrets Mode)
In auto-pairing mode, deleting `/etc/rdiffweb/ssh/id_ed25519*` and restarting the server automatically rotates the keypair and syncs all agents within 60 seconds.

In strict Docker Swarm secrets mode (`AUTO_PAIRING=false`), rotate keys without downtime by publishing a combined `server_ssh_pub_v2` (old + new public keys) to agents first, switching the server to `server_ssh_key_v2`, and then removing the old public key once pull backups succeed.

### Retention Policy & Periodic Restore Testing
You can configure retention and run purges from the web panel, or run them via CLI:

```bash
SERVER_CONTAINER="$(docker ps -q -f name=disasterman_disasterman)"

# Prune increments older than 30 days
docker exec "$SERVER_CONTAINER" bash -c '
set -euo pipefail
for node_dir in /backups/*; do
    [ -d "$node_dir/rdiff-backup-data" ] || continue
    rdiff-backup --remove-older-than 30D --force "$node_dir"
done
'

# Verify rdiff-backup metadata and SHA-1 checksums for a node
docker exec "$SERVER_CONTAINER" rdiff-backup --verify /backups/<node-hostname>
```

---

## Automated Checks

Run the automated test suite to verify syntax, mode auto-detection, auto-pairing, SSH forced commands, end-to-end pull/restore flows, and the web panel:

```bash
bash tests/test_pull_architecture.sh
```
