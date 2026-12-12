#!/usr/bin/env bash
set -euo pipefail

log() {
    local level="$1"
    shift
    printf '[%s] [%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$level" "$*" >&2
}

if [[ -z "${SERVER:-}" ]]; then
    log "WARN" "ENV SERVER not specified, using 'disasterman' as default"
    export SERVER="disasterman"
fi

if [[ -z "${CRON_SCHEDULE:-}" ]]; then
    log "WARN" "ENV CRON_SCHEDULE not specified, using '0 4 * * *' as default"
    export CRON_SCHEDULE="0 4 * * *"
fi

# Validate cron schedule has 5 whitespace-separated fields
read -r -a cron_fields <<< "$CRON_SCHEDULE"
if [[ "${#cron_fields[@]}" -ne 5 ]]; then
    log "ERROR" "Invalid CRON_SCHEDULE '$CRON_SCHEDULE': expected 5 cron fields (e.g. '0 4 * * *')."
    exit 1
fi

SSH_DIR="${SSH_DIR:-/root/.ssh}"
SSH_PRIVATE_KEY_FILE="${SSH_PRIVATE_KEY_FILE:-/run/secrets/agent_ssh_key}"
SSH_KNOWN_HOSTS_FILE="${SSH_KNOWN_HOSTS_FILE:-/run/secrets/server_known_hosts}"
SSH_IDENTITY_FILE="${SSH_DIR}/agent_key"
SSH_KNOWN_HOSTS_DEST="${SSH_DIR}/known_hosts"
SSH_CONFIG_FILE="${SSH_DIR}/config"

if [[ ! -s "$SSH_PRIVATE_KEY_FILE" ]]; then
    log "ERROR" "SSH private key not found or empty at '$SSH_PRIVATE_KEY_FILE'. Mount a Docker secret or volume and set SSH_PRIVATE_KEY_FILE if using a custom path."
    exit 1
fi

if [[ ! -s "$SSH_KNOWN_HOSTS_FILE" ]]; then
    log "ERROR" "SSH known_hosts file not found or empty at '$SSH_KNOWN_HOSTS_FILE'. Mount the server host public key via Docker secret or volume."
    exit 1
fi

mkdir -p "$SSH_DIR"
chmod 700 "$SSH_DIR"

install -m 600 "$SSH_PRIVATE_KEY_FILE" "$SSH_IDENTITY_FILE"
install -m 644 "$SSH_KNOWN_HOSTS_FILE" "$SSH_KNOWN_HOSTS_DEST"

cat > "$SSH_CONFIG_FILE" <<EOF
Host *
    IdentityFile $SSH_IDENTITY_FILE
    IdentitiesOnly yes
    StrictHostKeyChecking yes
    UserKnownHostsFile $SSH_KNOWN_HOSTS_DEST
    BatchMode yes
    ConnectTimeout 30
    ServerAliveInterval 30
    ServerAliveCountMax 3
EOF
chmod 600 "$SSH_CONFIG_FILE"

export SSH_IDENTITY_FILE
export SSH_KNOWN_HOSTS_DEST

# Install scheduled backup cron job
CRON_TEMPLATE="${CRON_TEMPLATE:-/backups.cron}"
CRON_DEST="${CRON_DEST:-/etc/cron.d/disasterman}"
envsubst '$CRON_SCHEDULE $SERVER' < "$CRON_TEMPLATE" > "$CRON_DEST"
chmod 644 "$CRON_DEST"
log "INFO" "Configured backup schedule '$CRON_SCHEDULE' targeting server '$SERVER'."

# Perform initial backup unless explicitly disabled
if [[ "${RUN_INITIAL_BACKUP:-true}" == "true" ]]; then
    log "INFO" "Running initial backup before starting cron..."
    /copy_all_volumes_except_untagged.sh
fi

log "INFO" "Starting cron daemon..."
exec cron -f
