#!/usr/bin/env bash
set -euo pipefail

log() {
    local level="$1"
    shift
    printf '[%s] [%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$level" "$*" >&2
}

SSHD_PID=""
CRON_PID=""
KEY_SYNC_PID=""
SHUTTING_DOWN=0

shutdown_services() {
    local pids=()
    [[ -n "$KEY_SYNC_PID" ]] && kill -0 "$KEY_SYNC_PID" 2>/dev/null && pids+=("$KEY_SYNC_PID")
    [[ -n "$CRON_PID" ]] && kill -0 "$CRON_PID" 2>/dev/null && pids+=("$CRON_PID")
    [[ -n "$SSHD_PID" ]] && kill -0 "$SSHD_PID" 2>/dev/null && pids+=("$SSHD_PID")

    if [[ "${#pids[@]}" -eq 0 ]]; then
        return 0
    fi

    for pid in "${pids[@]}"; do
        kill -TERM "$pid" 2>/dev/null || true
    done

    local deadline=$((SECONDS + 10))
    while (( SECONDS < deadline )); do
        local alive=0
        for pid in "${pids[@]}"; do
            if kill -0 "$pid" 2>/dev/null; then
                alive=1
                break
            fi
        done
        if [[ "$alive" -eq 0 ]]; then
            break
        fi
        sleep 0.2
    done

    for pid in "${pids[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
            log "WARN" "Process $pid did not stop within grace period; sending SIGKILL."
            kill -KILL "$pid" 2>/dev/null || true
        fi
        wait "$pid" 2>/dev/null || true
    done
}

handle_signal() {
    if [[ "$SHUTTING_DOWN" -eq 1 ]]; then
        return
    fi
    SHUTTING_DOWN=1
    log "INFO" "Shutdown signal received, stopping agent services..."
    shutdown_services
    log "INFO" "Agent shutdown complete."
    exit 0
}

trap handle_signal SIGINT SIGTERM

validate_node_name() {
    local name="$1"
    [[ -n "$name" && "$name" != "." && "$name" != ".." && "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]
}

export NODE_NAME="${NODE_NAME:-$(hostname)}"
if ! validate_node_name "$NODE_NAME"; then
    log "ERROR" "Invalid NODE_NAME '$NODE_NAME': must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$."
    exit 1
fi

export VOLUMES_DIR="${VOLUMES_DIR:-/volumes}"
export BACKUP_LOCK_FILE="${BACKUP_LOCK_FILE:-/var/lock/disasterman-backup.lock}"
export PULL_LAST_SUCCESS_FILE="${PULL_LAST_SUCCESS_FILE:-/var/lib/disasterman/last-pull-success}"
export HYBRID_PUSH_SKIP_WINDOW="${HYBRID_PUSH_SKIP_WINDOW:-82800}"
export RDIFF_BACKUP_BIN="${RDIFF_BACKUP_BIN:-/usr/bin/rdiff-backup}"
export ALLOW_HOT_RESTORE="${ALLOW_HOT_RESTORE:-true}"

if [[ "$ALLOW_HOT_RESTORE" != "true" && "$ALLOW_HOT_RESTORE" != "false" ]]; then
    log "ERROR" "Invalid ALLOW_HOT_RESTORE '$ALLOW_HOT_RESTORE': expected 'true' or 'false'."
    exit 1
fi

# Secret paths for Pull (new) and Push (legacy)
PULL_AUTHORIZED_KEY_FILE="${PULL_AUTHORIZED_KEY_FILE:-/run/secrets/server_ssh_pub}"
AGENT_SSH_HOST_KEY_FILE="${AGENT_SSH_HOST_KEY_FILE:-/run/secrets/agent_ssh_host_key}"
AGENT_SSH_HOST_KEYS_DIR="${AGENT_SSH_HOST_KEYS_DIR:-/etc/ssh/agent_host_keys}"
AGENT_SSH_PORT="${AGENT_SSH_PORT:-2222}"
AGENT_SSH_USER="${AGENT_SSH_USER:-root}"
AGENT_SSH_COMMAND="${AGENT_SSH_COMMAND:-/usr/local/bin/disasterman-ssh-command.sh}"
AGENT_PULL_ENV_FILE="${AGENT_PULL_ENV_FILE:-/etc/disasterman/agent-pull.env}"
AGENT_SSHD_CONFIG="${AGENT_SSHD_CONFIG:-/etc/ssh/sshd_config.disasterman-agent}"

SSH_DIR="${SSH_DIR:-/root/.ssh}"
SSH_PRIVATE_KEY_FILE="${SSH_PRIVATE_KEY_FILE:-/run/secrets/agent_ssh_key}"
SSH_KNOWN_HOSTS_FILE="${SSH_KNOWN_HOSTS_FILE:-/run/secrets/server_known_hosts}"
SSH_IDENTITY_FILE="${SSH_DIR}/agent_key"
SSH_KNOWN_HOSTS_DEST="${SSH_DIR}/known_hosts"
SSH_CONFIG_FILE="${SSH_DIR}/config"

AUTO_PAIRING="${AUTO_PAIRING:-true}"
export SERVER="${SERVER:-disasterman}"
export PAIRING_PORT="${PAIRING_PORT:-8081}"
export SERVER_PUBKEY_SYNC_INTERVAL="${SERVER_PUBKEY_SYNC_INTERVAL:-60}"
KEY_SYNC_BIN="${KEY_SYNC_BIN:-/usr/local/bin/sync_server_key.sh}"
ENABLE_KEY_SYNC=0

has_pull_secrets=0
if [[ -s "$PULL_AUTHORIZED_KEY_FILE" ]]; then
    has_pull_secrets=1
fi

has_push_secrets=0
if [[ -s "$SSH_PRIVATE_KEY_FILE" || -s "$SSH_KNOWN_HOSTS_FILE" ]]; then
    has_push_secrets=1
fi

BACKUP_MODE="${BACKUP_MODE:-auto}"
RESOLVED_MODE=""

case "$BACKUP_MODE" in
    auto)
        if [[ "$has_pull_secrets" -eq 1 && "$has_push_secrets" -eq 0 ]]; then
            RESOLVED_MODE="pull"
        elif [[ "$has_pull_secrets" -eq 1 && "$has_push_secrets" -eq 1 ]]; then
            RESOLVED_MODE="hybrid"
        elif [[ "$has_pull_secrets" -eq 0 && "$has_push_secrets" -eq 1 ]]; then
            RESOLVED_MODE="push"
        elif [[ "$AUTO_PAIRING" == "true" ]]; then
            RESOLVED_MODE="pull"
            log "INFO" "No SSH secrets mounted and AUTO_PAIRING=true: starting in zero-secret pull mode (auto-syncing server public key from '${SERVER}:${PAIRING_PORT}')."
        else
            log "ERROR" "No backup SSH secrets found. Mount '$PULL_AUTHORIZED_KEY_FILE' for pull mode, set AUTO_PAIRING=true for zero-secret mode, or mount '$SSH_PRIVATE_KEY_FILE' + '$SSH_KNOWN_HOSTS_FILE' for legacy push mode."
            exit 1
        fi
        ;;
    pull|hybrid|push)
        RESOLVED_MODE="$BACKUP_MODE"
        ;;
    *)
        log "ERROR" "Invalid BACKUP_MODE '$BACKUP_MODE': expected 'auto', 'pull', 'hybrid', or 'push'."
        exit 1
        ;;
esac

log "INFO" "Agent starting for node '$NODE_NAME' in '$RESOLVED_MODE' mode (configured BACKUP_MODE='$BACKUP_MODE', AUTO_PAIRING='$AUTO_PAIRING')."

if [[ "$RESOLVED_MODE" == "hybrid" ]]; then
    log "WARN" "Agent is running in HYBRID migration mode (pull SSH enabled + legacy push fallback). Once pull backups are verified, remove legacy push secrets (agent_ssh_key, server_known_hosts) to switch to pure pull mode."
elif [[ "$RESOLVED_MODE" == "push" ]]; then
    log "WARN" "Agent is running in LEGACY PUSH compatibility mode. Migrate to pull mode by mounting server_ssh_pub and agent_ssh_host_key secrets."
fi

configure_pull_sshd() {
    if [[ ! -s "$PULL_AUTHORIZED_KEY_FILE" && "$AUTO_PAIRING" != "true" ]]; then
        log "ERROR" "Server SSH public key not found or empty at '$PULL_AUTHORIZED_KEY_FILE' (and AUTO_PAIRING is disabled)."
        exit 1
    fi

    if [[ ! "$AGENT_SSH_PORT" =~ ^[0-9]+$ ]] || (( AGENT_SSH_PORT < 1 || AGENT_SSH_PORT > 65535 )); then
        log "ERROR" "Invalid AGENT_SSH_PORT '$AGENT_SSH_PORT'."
        exit 1
    fi

    local ssh_user_home
    if [[ "$AGENT_SSH_USER" == "root" ]]; then
        ssh_user_home="/root"
    else
        ssh_user_home="$(getent passwd "$AGENT_SSH_USER" | cut -d: -f6 || true)"
        if [[ -z "$ssh_user_home" ]]; then
            log "ERROR" "Configured AGENT_SSH_USER '$AGENT_SSH_USER' does not exist."
            exit 1
        fi
    fi

    local pull_ssh_dir="${PULL_SSH_DIR:-${ssh_user_home}/.ssh}"
    local authorized_keys_dest="${pull_ssh_dir}/authorized_keys_pull"
    local host_key_dest="${AGENT_HOST_KEY_DEST:-/etc/ssh/agent_ssh_host_key}"

    export AUTHORIZED_KEYS_DEST="$authorized_keys_dest"
    export AGENT_SSH_COMMAND
    export AGENT_SSH_USER

    mkdir -p "$(dirname "$host_key_dest")"
    if [[ "${DRY_RUN_CONFIG_ONLY:-false}" != "true" ]]; then
        mkdir -p /run/sshd
    fi
    if [[ -s "$AGENT_SSH_HOST_KEY_FILE" ]]; then
        install -m 600 "$AGENT_SSH_HOST_KEY_FILE" "$host_key_dest"
        log "INFO" "Loaded agent SSH host key from '$AGENT_SSH_HOST_KEY_FILE'."
    else
        mkdir -p "$AGENT_SSH_HOST_KEYS_DIR"
        chmod 700 "$AGENT_SSH_HOST_KEYS_DIR"
        if [[ ! -s "$AGENT_SSH_HOST_KEYS_DIR/ssh_host_ed25519_key" ]]; then
            log "INFO" "No AGENT_SSH_HOST_KEY_FILE mounted; generating ed25519 host key in '$AGENT_SSH_HOST_KEYS_DIR'."
            ssh-keygen -t ed25519 -N "" -f "$AGENT_SSH_HOST_KEYS_DIR/ssh_host_ed25519_key" >/dev/null
        fi
        install -m 600 "$AGENT_SSH_HOST_KEYS_DIR/ssh_host_ed25519_key" "$host_key_dest"
    fi

    mkdir -p "$pull_ssh_dir"
    chmod 700 "$pull_ssh_dir"
    : > "$authorized_keys_dest"

    local key_count=0
    if [[ -s "$PULL_AUTHORIZED_KEY_FILE" ]]; then
        ENABLE_KEY_SYNC=0
        local line
        while IFS= read -r line || [[ -n "$line" ]]; do
            line="${line%$'\r'}"
            [[ -z "$line" || "$line" == \#* ]] && continue
            if [[ ! "$line" =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)[[:space:]] ]]; then
                log "ERROR" "Invalid SSH public key entry in '$PULL_AUTHORIZED_KEY_FILE'."
                exit 1
            fi
            printf 'command="%s",restrict,no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty %s\n' \
                "$AGENT_SSH_COMMAND" "$line" >> "$authorized_keys_dest"
            key_count=$((key_count + 1))
        done < "$PULL_AUTHORIZED_KEY_FILE"

        if [[ "$key_count" -eq 0 ]]; then
            log "ERROR" "No valid SSH public keys found in '$PULL_AUTHORIZED_KEY_FILE'."
            exit 1
        fi
    else
        ENABLE_KEY_SYNC=1
        log "INFO" "Auto-pairing enabled: server public key will be synced from 'http://${SERVER}:${PAIRING_PORT}/server.pub' every ${SERVER_PUBKEY_SYNC_INTERVAL}s."
    fi

    chmod 600 "$authorized_keys_dest"
    if [[ "$AGENT_SSH_USER" != "root" ]]; then
        chown "$AGENT_SSH_USER":"$AGENT_SSH_USER" "$pull_ssh_dir" "$authorized_keys_dest"
    fi

    # Persist container environment for the forced SSH command wrapper
    mkdir -p "$(dirname "$AGENT_PULL_ENV_FILE")" "$(dirname "$PULL_LAST_SUCCESS_FILE")" "$(dirname "$BACKUP_LOCK_FILE")"
    {
        printf 'NODE_NAME=%q\n' "$NODE_NAME"
        printf 'VOLUMES_DIR=%q\n' "$VOLUMES_DIR"
        printf 'BACKUP_LOCK_FILE=%q\n' "$BACKUP_LOCK_FILE"
        printf 'PULL_LAST_SUCCESS_FILE=%q\n' "$PULL_LAST_SUCCESS_FILE"
        printf 'RDIFF_BACKUP_BIN=%q\n' "$RDIFF_BACKUP_BIN"
        printf 'ALLOW_HOT_RESTORE=%q\n' "$ALLOW_HOT_RESTORE"
    } > "$AGENT_PULL_ENV_FILE"
    chmod 644 "$AGENT_PULL_ENV_FILE"

    if [[ "$AGENT_SSH_USER" != "root" ]]; then
        chown -R "$AGENT_SSH_USER":"$AGENT_SSH_USER" "$(dirname "$PULL_LAST_SUCCESS_FILE")"
    fi

    local permit_root="forced-commands-only"
    if [[ "$AGENT_SSH_USER" != "root" ]]; then
        permit_root="no"
    fi

    mkdir -p "$(dirname "$AGENT_SSHD_CONFIG")"
    cat > "$AGENT_SSHD_CONFIG" <<EOF
Port $AGENT_SSH_PORT
HostKey $host_key_dest
PubkeyAuthentication yes
AuthorizedKeysFile $authorized_keys_dest
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PermitRootLogin $permit_root
AllowUsers $AGENT_SSH_USER
AllowTcpForwarding no
X11Forwarding no
AllowAgentForwarding no
PermitTunnel no
PermitUserEnvironment no
UsePAM no
EOF
    chmod 600 "$AGENT_SSHD_CONFIG"
    log "INFO" "Configured restricted pull SSH service on port $AGENT_SSH_PORT for user '$AGENT_SSH_USER' ($key_count authorized key(s), allow_hot_restore=$ALLOW_HOT_RESTORE)."
}

configure_push_cron() {
    if [[ -z "${SERVER:-}" ]]; then
        log "WARN" "ENV SERVER not specified, using 'disasterman' as default"
        export SERVER="disasterman"
    fi

    if [[ -z "${CRON_SCHEDULE:-}" ]]; then
        log "WARN" "ENV CRON_SCHEDULE not specified, using '0 4 * * *' as default"
        export CRON_SCHEDULE="0 4 * * *"
    fi

    local cron_fields=()
    read -r -a cron_fields <<< "$CRON_SCHEDULE"
    if [[ "${#cron_fields[@]}" -ne 5 ]]; then
        log "ERROR" "Invalid CRON_SCHEDULE '$CRON_SCHEDULE': expected 5 cron fields (e.g. '0 4 * * *')."
        exit 1
    fi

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
    if [[ "$RESOLVED_MODE" == "hybrid" ]]; then
        export HYBRID_MODE="true"
    else
        export HYBRID_MODE="false"
    fi

    local cron_template="${CRON_TEMPLATE:-/backups.cron}"
    local cron_dest="${CRON_DEST:-/etc/cron.d/disasterman}"
    mkdir -p "$(dirname "$cron_dest")"
    envsubst '$CRON_SCHEDULE $SERVER $NODE_NAME $HYBRID_MODE $PULL_LAST_SUCCESS_FILE $HYBRID_PUSH_SKIP_WINDOW' \
        < "$cron_template" > "$cron_dest"
    chmod 644 "$cron_dest"
    log "INFO" "Configured legacy push backup schedule '$CRON_SCHEDULE' targeting server '$SERVER' (HYBRID_MODE=$HYBRID_MODE)."
}

# Allow dry-run validation for automated tests
if [[ "${DRY_RUN_CONFIG_ONLY:-false}" == "true" ]]; then
    case "$RESOLVED_MODE" in
        pull)
            configure_pull_sshd
            ;;
        push)
            configure_push_cron
            ;;
        hybrid)
            configure_pull_sshd
            configure_push_cron
            ;;
    esac
    printf 'RESOLVED_MODE=%s\n' "$RESOLVED_MODE"
    printf 'ENABLE_KEY_SYNC=%s\n' "$ENABLE_KEY_SYNC"
    exit 0
fi

case "$RESOLVED_MODE" in
    pull)
        configure_pull_sshd
        if [[ "$ENABLE_KEY_SYNC" -eq 1 ]]; then
            "$KEY_SYNC_BIN" --once || true
            log "INFO" "Starting restricted read-only SSH daemon on port $AGENT_SSH_PORT with automatic server public key sync..."
            /usr/sbin/sshd -D -e -f "$AGENT_SSHD_CONFIG" &
            SSHD_PID=$!
            "$KEY_SYNC_BIN" &
            KEY_SYNC_PID=$!

            set +e
            wait -n "$SSHD_PID" "$KEY_SYNC_PID"
            exit_code=$?
            set -e

            if [[ "$SHUTTING_DOWN" -eq 1 ]]; then
                exit 0
            fi
            if ! kill -0 "$SSHD_PID" 2>/dev/null; then
                log "ERROR" "Agent sshd exited unexpectedly (status $exit_code); shutting down key sync..."
            elif ! kill -0 "$KEY_SYNC_PID" 2>/dev/null; then
                log "ERROR" "Agent key sync exited unexpectedly (status $exit_code); shutting down sshd..."
            fi
            shutdown_services
            exit "${exit_code:-1}"
        else
            log "INFO" "Starting restricted read-only SSH daemon on port $AGENT_SSH_PORT (pure pull mode, no outbound credentials)..."
            exec /usr/sbin/sshd -D -e -f "$AGENT_SSHD_CONFIG"
        fi
        ;;
    push)
        configure_push_cron
        if [[ "${RUN_INITIAL_BACKUP:-true}" == "true" ]]; then
            log "INFO" "Running initial legacy push backup before starting cron..."
            /copy_all_volumes_except_untagged.sh
        fi
        log "INFO" "Starting cron daemon (legacy push mode)..."
        exec cron -f
        ;;
    hybrid)
        configure_pull_sshd
        configure_push_cron

        if [[ "$ENABLE_KEY_SYNC" -eq 1 ]]; then
            "$KEY_SYNC_BIN" --once || true
        fi

        log "INFO" "Starting restricted read-only SSH daemon on port $AGENT_SSH_PORT..."
        /usr/sbin/sshd -D -e -f "$AGENT_SSHD_CONFIG" &
        SSHD_PID=$!

        log "INFO" "Starting cron daemon (hybrid push fallback)..."
        cron -f &
        CRON_PID=$!

        wait_pids=("$SSHD_PID" "$CRON_PID")
        if [[ "$ENABLE_KEY_SYNC" -eq 1 ]]; then
            "$KEY_SYNC_BIN" &
            KEY_SYNC_PID=$!
            wait_pids+=("$KEY_SYNC_PID")
        fi

        log "INFO" "Agent hybrid initialization complete (sshd PID=$SSHD_PID, cron PID=$CRON_PID, keySync PID=${KEY_SYNC_PID:-disabled})."

        set +e
        wait -n "${wait_pids[@]}"
        exit_code=$?
        set -e

        if [[ "$SHUTTING_DOWN" -eq 1 ]]; then
            exit 0
        fi

        if ! kill -0 "$SSHD_PID" 2>/dev/null; then
            log "ERROR" "Agent sshd exited unexpectedly (status $exit_code); shutting down remaining services..."
        elif ! kill -0 "$CRON_PID" 2>/dev/null; then
            log "ERROR" "Agent cron exited unexpectedly (status $exit_code); shutting down remaining services..."
        elif [[ -n "$KEY_SYNC_PID" ]] && ! kill -0 "$KEY_SYNC_PID" 2>/dev/null; then
            log "ERROR" "Agent key sync exited unexpectedly (status $exit_code); shutting down remaining services..."
        fi

        shutdown_services
        exit "${exit_code:-1}"
        ;;
esac
