# DisasterMan

Automatic backup and recovery manager for **Docker Swarm**, powered by [rdiff-backup](https://www.nongnu.org/rdiff-backup/) and a built-in web administration panel.

Install it once on your Swarm cluster and keep every node's named volumes backed up automatically—no manual scripts, no Docker secrets required.

## What it does
- **Automatic incremental backups** of all named Docker volumes (`/var/lib/docker/volumes`, excluding anonymous volumes) from every Swarm node to a designated backup server node.
- **Built-in web panel (port 8080)** to monitor cluster nodes, browse backup history by date, download files/archives, manage users and retention policies, and run **hot restores** of a single volume or an entire node in a few clicks.
- **Zero-secret setup:** deploys with a single `stack.yml` and automatically re-pairs if you reinstall a worker node or move the backup server to another host.

![DisasterMan Web Panel](docs/panel-dashboard.jpg)

> **Docker Swarm only — do NOT use `docker-compose`.**  
> DisasterMan backs up `/var/lib/docker/volumes` from agent nodes to the server node. Running both on the same machine with `docker-compose` would back up the `backups` volume recursively and fill your disk.

---

## Installation

### 1. Label the backup server node
Choose the Swarm node that will store backups so the agent never runs on it:

```bash
docker node update --label-add backups=server <server-node-name>
```

### 2. Deploy the stack
```bash
git clone https://github.com/QbitArtifacts/disasterman
cd disasterman
# Optional: edit stack.yml to set ADMIN_PASSWORD, CRON_SCHEDULE (default 04:00 UTC), or SMTP settings
docker stack deploy -c stack.yml disasterman
```

No Docker Swarm secrets are required. If you leave `ADMIN_PASSWORD` unset, DisasterMan generates a strong password on first boot and prints it once in the server logs:

```bash
docker service logs disasterman_disasterman
```

### 3. Open the web panel
Visit `http://<server-ip>:8080` (for internet-facing setups, place it behind a TLS reverse proxy and set `EXTERNAL_URL`) and sign in with `admin` and your password.

---

## Updating an existing deployment
You can update both services in place without modifying `stack.yml` or losing backup history:

```bash
docker service update --image qbitartifacts/disasterman:2.0.0 disasterman_disasterman
docker service update --image qbitartifacts/disasterman-agent:2.0.0 disasterman_agent
```

---

## Technical Documentation
For the Pull architecture, security model, hot-restore CLI, zero-downtime v1.x migration, optional Docker Swarm secrets mode, TLS reverse proxy config, full environment variable reference, and tests, see **[ARCHITECTURE.md](ARCHITECTURE.md)**.
