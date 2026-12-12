#!/usr/bin/env bash
set -euo pipefail

log() {
    local level="$1"
    shift
    printf '[%s] [%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$level" "$*" >&2
}

SERVER="${SERVER:-}"
if [[ -z "$SERVER" ]]; then
    log "ERROR" "SERVER environment variable is not set."
    exit 1
fi

VOLUMES_DIR="${VOLUMES_DIR:-/volumes}"
LOCK_FILE="${BACKUP_LOCK_FILE:-/var/lock/disasterman-backup.lock}"
SSH_IDENTITY_FILE="${SSH_IDENTITY_FILE:-/root/.ssh/agent_key}"
SSH_KNOWN_HOSTS_DEST="${SSH_KNOWN_HOSTS_DEST:-/root/.ssh/known_hosts}"
RDIFF_BACKUP_BIN="${RDIFF_BACKUP_BIN:-/usr/bin/rdiff-backup}"
NODE_NAME="${NODE_NAME:-$(hostname)}"
HYBRID_MODE="${HYBRID_MODE:-false}"
PULL_LAST_SUCCESS_FILE="${PULL_LAST_SUCCESS_FILE:-/var/lib/disasterman/last-pull-success}"
HYBRID_PUSH_SKIP_WINDOW="${HYBRID_PUSH_SKIP_WINDOW:-82800}"

if [[ ! -d "$VOLUMES_DIR" ]]; then
    log "ERROR" "Volumes directory '$VOLUMES_DIR' does not exist."
    exit 1
fi

if [[ ! -r "$SSH_IDENTITY_FILE" ]]; then
    log "ERROR" "SSH private key '$SSH_IDENTITY_FILE' is missing or unreadable."
    exit 1
fi

if [[ ! -r "$SSH_KNOWN_HOSTS_DEST" ]]; then
    log "ERROR" "SSH known_hosts file '$SSH_KNOWN_HOSTS_DEST' is missing or unreadable."
    exit 1
fi

mkdir -p "$(dirname "$LOCK_FILE")"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    log "WARN" "Another backup process is already running (lock: $LOCK_FILE). Skipping overlapping run."
    exit 0
fi

# In hybrid migration mode, skip legacy push if a pull backup already succeeded recently
if [[ "$HYBRID_MODE" == "true" && -r "$PULL_LAST_SUCCESS_FILE" ]]; then
    last_pull_ts="$(tr -d '[:space:]' < "$PULL_LAST_SUCCESS_FILE" || true)"
    now_ts="$(date -u +%s)"
    if [[ "$last_pull_ts" =~ ^[0-9]+$ ]] && (( now_ts - last_pull_ts < HYBRID_PUSH_SKIP_WINDOW )); then
        log "INFO" "Skipping legacy push backup for node '$NODE_NAME': pull backup succeeded $((now_ts - last_pull_ts))s ago (window: ${HYBRID_PUSH_SKIP_WINDOW}s)."
        exit 0
    fi
fi

EXCLUDEFILE="$(mktemp /tmp/disasterman-exclude.XXXXXX)"
cleanup() {
    rm -f "$EXCLUDEFILE"
}
trap cleanup EXIT

shopt -s nullglob
excluded_count=0
for entry in "$VOLUMES_DIR"/*; do
    name="$(basename "$entry")"
    if [[ "$name" =~ ^[a-f0-9]{64}$ ]]; then
        printf '%s\n' "$entry" >> "$EXCLUDEFILE"
        excluded_count=$((excluded_count + 1))
    fi
done
shopt -u nullglob

log "INFO" "Starting legacy push backup for node '$NODE_NAME' to '$SERVER::/backups/$NODE_NAME' (excluding $excluded_count anonymous volumes)."

REMOTE_SCHEMA="ssh -C -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=${SSH_KNOWN_HOSTS_DEST} -o IdentitiesOnly=yes -i ${SSH_IDENTITY_FILE} %s rdiff-backup --server"

status=0
"$RDIFF_BACKUP_BIN" \
    --remote-schema "$REMOTE_SCHEMA" \
    --exclude-filelist "$EXCLUDEFILE" \
    "$VOLUMES_DIR" \
    "${SERVER}::/backups/${NODE_NAME}" || status=$?

if [[ "$status" -ne 0 ]]; then
    log "ERROR" "Backup for node '$NODE_NAME' failed with exit code $status."
    exit "$status"
fi

log "INFO" "Backup for node '$NODE_NAME' completed successfully."
