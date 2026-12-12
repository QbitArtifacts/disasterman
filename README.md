# DisasterMan
Backup and recovery manager tool for Docker Swarm powered by
[rdiff-backup](https://www.nongnu.org/rdiff-backup/) for incremental copies and
[rdiffweb](https://github.com/ikus060/rdiffweb) for browsing and restoring backups.

The system runs one _agent_ container on every worker/client node (`mode: global`) and one
_server_ container that stores all backups. Each agent mounts `/var/lib/docker/volumes` in
read-only mode (`:ro`) and backs up all named Docker volumes (anonymous 64-hex-character
volumes are excluded) to the server over SSH with strict host-key verification. By default,
backups run once per day at `04:00 UTC` (`0 4 * * *`).

The _server_ container exposes the rdiffweb UI on port `8080`.

# For Docker Swarm
This project is designed for Docker Swarm mode and is not supported on other orchestrators.

# NOT for `docker-compose`
Do not deploy this stack with `docker-compose`. DisasterMan backs up all named volumes in
`/var/lib/docker/volumes` from every node where the agent runs to the node running the server.
Running both the server and the agent on the same host with `docker-compose` would back up the
`backups` volume recursively and fill the disk.

# Prerequisites & Installation

## 1. Label the backup server node
Label the Swarm node that will host the backup server so the agent is never scheduled on it:
```bash
docker node update --label-add backups=server <server-node-name>
```

## 2. Generate runtime SSH keys and Docker Swarm secrets
No private keys, host keys, or default passwords are included in the repository or Docker images.
Generate dedicated keys outside the repository and store them as Docker Swarm secrets:

```bash
# Create a temporary working directory with restricted permissions
TMP_KEYS="$(mktemp -d)"
chmod 700 "$TMP_KEYS"

# 1. Agent SSH keypair (used by agents to push backups to the server)
ssh-keygen -t ed25519 -N "" -C "disasterman-agent" -f "$TMP_KEYS/agent_ssh_key"

# 2. Server SSH host keypair (identifies the server to agents)
ssh-keygen -t ed25519 -N "" -C "disasterman-server" -f "$TMP_KEYS/server_ssh_host_key"

# 3. Build server_known_hosts using the Swarm service name ("disasterman")
printf 'disasterman %s\n' "$(cat "$TMP_KEYS/server_ssh_host_key.pub")" > "$TMP_KEYS/server_known_hosts"

# 4. Create Docker Swarm secrets
docker secret create disasterman_agent_ssh_key "$TMP_KEYS/agent_ssh_key"
docker secret create disasterman_agent_ssh_pub "$TMP_KEYS/agent_ssh_key.pub"
docker secret create disasterman_server_ssh_host_key "$TMP_KEYS/server_ssh_host_key"
docker secret create disasterman_server_known_hosts "$TMP_KEYS/server_known_hosts"

# 5. Create a strong admin password secret (enter password without trailing newline)
printf '%s' 'REPLACE_WITH_STRONG_PASSWORD' | docker secret create disasterman_admin_password -

# Optional: create SMTP password secret if email notifications are enabled
# printf '%s' 'REPLACE_WITH_SMTP_PASSWORD' | docker secret create disasterman_smtp_password -

# 6. Remove temporary key files from disk
rm -rf "$TMP_KEYS"
```

## 3. Build or pin release images
`stack.yml` pins image tags via `${DISASTERMAN_VERSION:-1.0.0}` rather than `:master` or `:latest`.
If building locally or pushing to your registry, tag both images with an explicit version:

```bash
export DISASTERMAN_VERSION=1.0.0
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

# Options
Options are passed via environment variables, Docker Swarm secrets, and
[node labels](https://docs.docker.com/engine/swarm/manage-nodes/).

## Node labels
In `stack.yml`, the server is constrained to `node.labels.backups == server` and the agents
run globally on all other nodes (`node.labels.backups != server`).

## Environment Variables

### Agent
* `SERVER` — Hostname or Swarm service name of the backup server (default: `disasterman`).
* `CRON_SCHEDULE` — Standard 5-field cron schedule for backups (default: `0 4 * * *`, daily at 04:00 UTC).
* `SSH_PRIVATE_KEY_FILE` — Path to the runtime SSH private key (default: `/run/secrets/agent_ssh_key`).
* `SSH_KNOWN_HOSTS_FILE` — Path to the server `known_hosts` file for strict host-key verification (default: `/run/secrets/server_known_hosts`).
* `RUN_INITIAL_BACKUP` — Run an initial backup on container startup before starting cron (default: `true`).
* `NODE_NAME` — Override the directory name under `/backups` for this node (default: container hostname).

### Server
* `HEADER_NAME` — Header title shown in the rdiffweb UI (default: `DisasterMan`).
* `DEFAULT_THEME` — UI color theme (`default`, `blue`, `orange`, or `custom`; default: `orange`).
* `EXTERNAL_URL` — Public base URL used for redirects and email notification links when served behind a TLS reverse proxy (e.g. `https://backups.example.com`).
* `ADMIN_USER` — Administrator username created/managed on startup with `/backups` as its root directory (default: `admin`).
* `ADMIN_PASSWORD_FILE` — Path to the file/secret containing the administrator password (default: `/run/secrets/admin_password`). `ADMIN_PASSWORD` is also accepted as a fallback, but secrets are strongly recommended. The password is supplied to rdiffweb via `RDIFFWEB_ADMIN_PASSWORD` and stored using Argon2 hashing rather than written to `rdw.conf`.
* `LOG_LEVEL` — rdiffweb logging level (`ERROR`, `WARN`, `INFO`, or `DEBUG`; default: `INFO`). Logs stream to container stdout/stderr (`docker service logs disasterman_disasterman`).
* `MAX_DEPTH` — Maximum directory depth scanned under `/backups` to discover repositories (default: `3`).
* `SSH_AUTHORIZED_KEY_FILE` — Path to the agent SSH public key(s) (default: `/run/secrets/agent_ssh_pub`).
* `SSH_HOST_KEY_FILE` — Path to the server SSH private host key (default: `/run/secrets/server_ssh_host_key`). If omitted, a persistent key is generated in `SSH_HOST_KEYS_DIR` (`/etc/ssh/host_keys`).
* `SSH_ALLOW_RESTORE` — By default (`false`), agent SSH keys are restricted with `rdiff-backup --server --restrict-update-only /backups` so agents can push backups but cannot read or overwrite other nodes' backups. Set to `true` only if you need remote CLI restores over the agent key (`--restrict /backups`).
* `SMTP_HOST` — SMTP server used for email notifications in `<host>` or `<host>:<port>` format (e.g. `smtp.example.com:587`).
* `SMTP_ENCRYPTION` — SMTP encryption mode (`none`, `ssl`, or `starttls`; default: `none`).
* `SMTP_FROM` — Sender email address (`From:`) for notifications.
* `SMTP_USERNAME` — Username for SMTP authentication.
* `SMTP_PASSWORD_FILE` — Path to the secret containing the SMTP password (default: `/run/secrets/smtp_password`). `SMTP_PASSWORD` is also accepted as a fallback and passed to rdiffweb via `RDIFFWEB_EMAIL_PASSWORD`.
* `EMAIL_NOTIFICATION_TIME` — Daily time (`HH:MM`) when inactive-backup notification emails are sent (default: `23:00`).

# Exposing the Web UI Securely Behind TLS
The server container runs rdiffweb over plain HTTP on port `8080`. Do not expose port `8080` directly to the internet; place a TLS-terminating reverse proxy (such as Nginx, Traefik, or Caddy) in front of the `disasterman` service:

1. In `stack.yml`, remove the direct `ports:` mapping (when the reverse proxy shares a Docker Swarm overlay network with `disasterman`) or restrict it to loopback (`127.0.0.1:8080:8080` when the proxy runs on the same host).
2. Set `EXTERNAL_URL=https://backups.example.com` on the `disasterman` service so rdiffweb generates HTTPS links in redirects and email notifications.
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
On startup, each agent loads its SSH private key and server `known_hosts` from runtime secrets,
runs an initial backup (unless `RUN_INITIAL_BACKUP=false`), and installs the cron job defined by
`CRON_SCHEDULE` (default: `0 4 * * *`).

- Source volumes are mounted read-only (`/var/lib/docker/volumes:/volumes:ro`).
- Overlapping runs are prevented with `flock` (`/var/lock/disasterman-backup.lock`).
- Temporary exclude files are created with `mktemp` and always removed on exit via `trap`.
- Cron output and errors are streamed to container stdout/stderr (`docker service logs disasterman_agent`).
- SSH enforces `StrictHostKeyChecking=yes` and `BatchMode=yes`, and the server restricts `sshd` to `PermitRootLogin forced-commands-only` with no password authentication or forwarding.

# Restore Process

## Web Interface
Open your TLS reverse proxy URL (for example, `https://backups.example.com`; or `http://<server-ip>:8080`
if exposed directly on an internal network), sign in with the `ADMIN_USER` account (default `admin`)
and the password stored in `disasterman_admin_password`, browse the node and volume history, and
download the files or archive you need.

## Console (Server Container)
Because agent containers mount `/volumes` read-only and SSH keys are restricted to update-only
by default, run CLI restores from the server container into a staging directory and then copy
the restored data to the target volume:

```bash
# Find the running server container on the backup server node
SERVER_CONTAINER="$(docker ps -q -f name=disasterman_disasterman)"

# Example: restore a named volume from 10 days ago into a staging directory
docker exec "$SERVER_CONTAINER" \
    rdiff-backup --restore-as-of 10D /backups/<node-hostname>/<volume-name> /tmp/restore-staging/<volume-name>
```

# Operations & Maintenance

## Rotating SSH Keys
Docker Swarm secrets are immutable. To rotate the agent keypair without downtime:

1. Generate a new ed25519 keypair (`agent_ssh_key_v2` / `agent_ssh_key_v2.pub`).
2. Create a combined public key file containing both the current and new public keys, and create a new secret `disasterman_agent_ssh_pub_v2`.
3. Update `stack.yml` so `disasterman` references `disasterman_agent_ssh_pub_v2` and redeploy (`docker stack deploy -c stack.yml disasterman`).
4. Create `disasterman_agent_ssh_key_v2` with the new private key, update `stack.yml` for `agent`, and redeploy.
5. Once all agents succeed with the new key, create `disasterman_agent_ssh_pub_v3` containing only the new public key, update `stack.yml`, redeploy, and remove the old secrets (`docker secret rm ...`).

To rotate the server SSH host key, follow the same staged approach by putting both the old and new host public keys in `disasterman_server_known_hosts_v2` before switching `disasterman_server_ssh_host_key_v2`, then removing the old host key from `known_hosts` once the server is updated.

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
