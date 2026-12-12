#!/usr/bin/env bash
set -euo pipefail

log() {
    local level="$1"
    shift
    printf '[%s] [%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$level" "$*" >&2
}

validate_node_name() {
    local name="$1"
    [[ -n "$name" && "$name" != "." && "$name" != ".." && "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]
}

validate_volumes_dir() {
    local dir="$1"
    [[ "$dir" =~ ^/[A-Za-z0-9._/-]*$ && "$dir" != *".."* ]]
}

BACKUPS_DIR="${BACKUPS_DIR:-/backups}"
PULL_LOCK_FILE="${PULL_LOCK_FILE:-/var/lock/disasterman-pull.lock}"
NODE_LOCK_DIR="${NODE_LOCK_DIR:-$(dirname "$PULL_LOCK_FILE")}"
SERVER_SSH_IDENTITY_FILE="${SERVER_SSH_IDENTITY_FILE:-/home/disasterman/.ssh/server_key}"
AGENT_KNOWN_HOSTS_DEST="${AGENT_KNOWN_HOSTS_DEST:-/home/disasterman/.ssh/agent_known_hosts}"
AGENT_SERVICE="${AGENT_SERVICE:-agent}"
AGENT_DISCOVERY_HOST="${AGENT_DISCOVERY_HOST:-tasks.${AGENT_SERVICE}}"
AGENT_TARGETS="${AGENT_TARGETS:-}"
AGENT_SSH_PORT="${AGENT_SSH_PORT:-2222}"
AGENT_SSH_USER="${AGENT_SSH_USER:-root}"
AGENT_HOST_KEY_ALIAS="${AGENT_HOST_KEY_ALIAS:-disasterman-agent}"
SSH_CONNECT_TIMEOUT="${SSH_CONNECT_TIMEOUT:-30}"
RDIFF_BACKUP_BIN="${RDIFF_BACKUP_BIN:-/usr/bin/rdiff-backup}"
SSH_BIN="${SSH_BIN:-ssh}"
RESOLVED_MODE="${RESOLVED_MODE:-pull}"

if [[ ! -d "$BACKUPS_DIR" ]]; then
    log "ERROR" "Backups directory '$BACKUPS_DIR' does not exist."
    exit 1
fi

if [[ ! -r "$SERVER_SSH_IDENTITY_FILE" ]]; then
    log "ERROR" "Server SSH private key '$SERVER_SSH_IDENTITY_FILE' is missing or unreadable."
    exit 1
fi

AGENT_STRICT_HOST_KEY_CHECKING="${AGENT_STRICT_HOST_KEY_CHECKING:-auto}"
if [[ "$AGENT_STRICT_HOST_KEY_CHECKING" == "auto" ]]; then
    if [[ -n "$AGENT_KNOWN_HOSTS_DEST" && -r "$AGENT_KNOWN_HOSTS_DEST" ]]; then
        AGENT_STRICT_HOST_KEY_CHECKING="yes"
    else
        AGENT_STRICT_HOST_KEY_CHECKING="no"
    fi
fi

if [[ "$AGENT_STRICT_HOST_KEY_CHECKING" == "yes" ]]; then
    if [[ -z "$AGENT_KNOWN_HOSTS_DEST" || ! -r "$AGENT_KNOWN_HOSTS_DEST" ]]; then
        log "ERROR" "Agent known_hosts file '$AGENT_KNOWN_HOSTS_DEST' is missing or unreadable while strict host key checking is enabled."
        exit 1
    fi
fi

mkdir -p "$(dirname "$PULL_LOCK_FILE")" "$NODE_LOCK_DIR"
exec 9>"$PULL_LOCK_FILE"
if ! flock -n 9; then
    log "WARN" "Another pull backup cycle is already running (lock: $PULL_LOCK_FILE). Skipping overlapping run."
    exit 0
fi

discover_targets() {
    if [[ -n "$AGENT_TARGETS" ]]; then
        local normalized="${AGENT_TARGETS//,/ }"
        local t
        for t in $normalized; do
            [[ -n "$t" ]] && printf '%s\n' "$t"
        done | sort -u
        return 0
    fi

    # Resolve all running task replicas of the global Swarm agent service
    getent ahosts "$AGENT_DISCOVERY_HOST" 2>/dev/null \
        | awk '$2 == "STREAM" { print $1 }' \
        | sort -u || true
}

mapfile -t targets < <(discover_targets)

if [[ "${#targets[@]}" -eq 0 ]]; then
    if [[ "$RESOLVED_MODE" == "hybrid" ]]; then
        log "INFO" "No pull agent replicas discovered at '$AGENT_DISCOVERY_HOST' (hybrid mode: legacy push agents may still be active)."
        exit 0
    fi
    log "WARN" "No agent replicas discovered at '$AGENT_DISCOVERY_HOST'."
    exit 1
fi

log "INFO" "Discovered ${#targets[@]} agent replica(s) via '${AGENT_TARGETS:-$AGENT_DISCOVERY_HOST}'."

SSH_COMMON_OPTS=(
    -p "$AGENT_SSH_PORT"
    -l "$AGENT_SSH_USER"
    -i "$SERVER_SSH_IDENTITY_FILE"
    -o BatchMode=yes
    -o IdentitiesOnly=yes
    -o "ConnectTimeout=${SSH_CONNECT_TIMEOUT}"
    -o ServerAliveInterval=30
    -o ServerAliveCountMax=3
)

if [[ "$AGENT_STRICT_HOST_KEY_CHECKING" == "yes" ]]; then
    SSH_COMMON_OPTS+=(
        -o StrictHostKeyChecking=yes
        -o "HostKeyAlias=${AGENT_HOST_KEY_ALIAS}"
        -o "UserKnownHostsFile=${AGENT_KNOWN_HOSTS_DEST}"
    )
    REMOTE_SCHEMA="${SSH_BIN} -C -p ${AGENT_SSH_PORT} -l ${AGENT_SSH_USER} -i ${SERVER_SSH_IDENTITY_FILE} -o BatchMode=yes -o StrictHostKeyChecking=yes -o HostKeyAlias=${AGENT_HOST_KEY_ALIAS} -o UserKnownHostsFile=${AGENT_KNOWN_HOSTS_DEST} -o IdentitiesOnly=yes -o ConnectTimeout=${SSH_CONNECT_TIMEOUT} -o ServerAliveInterval=30 -o ServerAliveCountMax=3 %s rdiff-backup --server"
else
    SSH_COMMON_OPTS+=(
        -o StrictHostKeyChecking=no
        -o UserKnownHostsFile=/dev/null
        -o LogLevel=ERROR
    )
    REMOTE_SCHEMA="${SSH_BIN} -C -p ${AGENT_SSH_PORT} -l ${AGENT_SSH_USER} -i ${SERVER_SSH_IDENTITY_FILE} -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o IdentitiesOnly=yes -o ConnectTimeout=${SSH_CONNECT_TIMEOUT} -o ServerAliveInterval=30 -o ServerAliveCountMax=3 %s rdiff-backup --server"
fi

declare -A seen_nodes=()
succeeded_count=0
failed_count=0

for target in "${targets[@]}"; do
    log "INFO" "Querying metadata from agent replica '$target'..."
    meta_output=""
    if ! meta_output="$("$SSH_BIN" "${SSH_COMMON_OPTS[@]}" "$target" "node-info" 2>&1)"; then
        log "ERROR" "Failed to query node-info from agent '$target': $meta_output"
        failed_count=$((failed_count + 1))
        continue
    fi

    node_name=""
    remote_volumes_dir="/volumes"
    excludefile="$(mktemp /tmp/disasterman-pull-exclude.XXXXXX)"
    excluded_count=0

    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        case "$line" in
            NODE_NAME=*)
                node_name="${line#NODE_NAME=}"
                ;;
            VOLUMES_DIR=*)
                remote_volumes_dir="${line#VOLUMES_DIR=}"
                ;;
            EXCLUDE=*)
                excl_path="${line#EXCLUDE=}"
                if [[ "$excl_path" =~ ^/[A-Za-z0-9._/-]+/[a-f0-9]{64}$ && "$excl_path" != *".."* ]]; then
                    printf '%s\n' "$excl_path" >> "$excludefile"
                    excluded_count=$((excluded_count + 1))
                fi
                ;;
        esac
    done <<< "$meta_output"

    if ! validate_node_name "$node_name"; then
        log "ERROR" "Agent '$target' returned invalid NODE_NAME '$node_name'; refusing backup."
        rm -f "$excludefile"
        failed_count=$((failed_count + 1))
        continue
    fi

    if ! validate_volumes_dir "$remote_volumes_dir"; then
        log "ERROR" "Agent '$target' (node '$node_name') returned invalid VOLUMES_DIR '$remote_volumes_dir'; refusing backup."
        rm -f "$excludefile"
        failed_count=$((failed_count + 1))
        continue
    fi

    if [[ -n "${seen_nodes[$node_name]+x}" ]]; then
        log "ERROR" "Duplicate NODE_NAME '$node_name' reported by agent '$target' (already seen on '${seen_nodes[$node_name]}'); skipping to protect node isolation."
        rm -f "$excludefile"
        failed_count=$((failed_count + 1))
        continue
    fi
    seen_nodes["$node_name"]="$target"

    node_lock="${NODE_LOCK_DIR}/disasterman-node-${node_name}.lock"
    dest_dir="${BACKUPS_DIR}/${node_name}"

    log "INFO" "Pulling backup for node '$node_name' from '${target}::${remote_volumes_dir}' into '${dest_dir}' (excluding $excluded_count anonymous volumes)."

    status=0
    (
        exec 8>"$node_lock"
        if ! flock -n 8; then
            log "WARN" "Backup lock already held for node '$node_name' ($node_lock); skipping."
            exit 75
        fi
        "$RDIFF_BACKUP_BIN" \
            --remote-schema "$REMOTE_SCHEMA" \
            --exclude-filelist "$excludefile" \
            --exclude-regexp "^${remote_volumes_dir}/[a-f0-9]{64}$" \
            "${target}::${remote_volumes_dir}" \
            "$dest_dir"
    ) || status=$?

    rm -f "$excludefile"

    if [[ "$status" -eq 0 ]]; then
        log "INFO" "Pull backup for node '$node_name' ($target) completed successfully."
        succeeded_count=$((succeeded_count + 1))
    elif [[ "$status" -eq 75 ]]; then
        log "WARN" "Pull backup for node '$node_name' ($target) skipped due to active lock."
    else
        log "ERROR" "Pull backup for node '$node_name' ($target) failed with exit code $status."
        failed_count=$((failed_count + 1))
    fi
done

log "INFO" "Pull backup cycle finished: discovered=${#targets[@]}, succeeded=${succeeded_count}, failed=${failed_count}."

if [[ "$failed_count" -gt 0 ]]; then
    exit 1
fi
exit 0
