#!/usr/bin/env bash
set -euo pipefail

log() {
    local level="$1"
    shift
    printf '[%s] [%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$level" "$*" >&2
}

AGENT_PULL_ENV_FILE="${AGENT_PULL_ENV_FILE:-/etc/disasterman/agent-pull.env}"
if [[ -r "$AGENT_PULL_ENV_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$AGENT_PULL_ENV_FILE"
fi

VOLUMES_DIR="${VOLUMES_DIR:-/volumes}"
NODE_NAME="${NODE_NAME:-$(hostname)}"
BACKUP_LOCK_FILE="${BACKUP_LOCK_FILE:-/var/lock/disasterman-backup.lock}"
PULL_LAST_SUCCESS_FILE="${PULL_LAST_SUCCESS_FILE:-/var/lib/disasterman/last-pull-success}"
RDIFF_BACKUP_BIN="${RDIFF_BACKUP_BIN:-/usr/bin/rdiff-backup}"

validate_node_name() {
    local name="$1"
    if [[ -z "$name" || "$name" == "." || "$name" == ".." ]]; then
        return 1
    fi
    if [[ ! "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; then
        return 1
    fi
    return 0
}

if ! validate_node_name "$NODE_NAME"; then
    log "ERROR" "Refusing request: invalid NODE_NAME '$NODE_NAME'."
    exit 1
fi

if [[ ! -d "$VOLUMES_DIR" ]]; then
    log "ERROR" "Volumes directory '$VOLUMES_DIR' does not exist."
    exit 1
fi

ORIG_CMD="${SSH_ORIGINAL_COMMAND:-}"

case "$ORIG_CMD" in
    "node-info")
        printf 'NODE_NAME=%s\n' "$NODE_NAME"
        printf 'VOLUMES_DIR=%s\n' "$VOLUMES_DIR"
        shopt -s nullglob
        for entry in "$VOLUMES_DIR"/*; do
            name="$(basename "$entry")"
            if [[ "$name" =~ ^[a-f0-9]{64}$ ]]; then
                printf 'EXCLUDE=%s\n' "$entry"
            fi
        done
        shopt -u nullglob
        exit 0
        ;;
    "rdiff-backup --server")
        mkdir -p "$(dirname "$BACKUP_LOCK_FILE")"
        exec 9>"$BACKUP_LOCK_FILE"
        if ! flock -n 9; then
            log "WARN" "Another backup process is already running on node '$NODE_NAME' (lock: $BACKUP_LOCK_FILE)."
            exit 75
        fi

        status=0
        "$RDIFF_BACKUP_BIN" --server --restrict-read-only "$VOLUMES_DIR" || status=$?

        if [[ "$status" -eq 0 ]]; then
            mkdir -p "$(dirname "$PULL_LAST_SUCCESS_FILE")"
            tmp_marker="$(mktemp "${PULL_LAST_SUCCESS_FILE}.XXXXXX")"
            date -u +%s > "$tmp_marker"
            mv -f "$tmp_marker" "$PULL_LAST_SUCCESS_FILE"
        fi
        exit "$status"
        ;;
    *)
        log "ERROR" "Refused unauthorized SSH command on agent node '$NODE_NAME'."
        exit 126
        ;;
esac
