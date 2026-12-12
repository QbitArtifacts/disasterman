#!/usr/bin/env bash
set -euo pipefail

log() {
    local level="$1"
    shift
    printf '[%s] [%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$level" "$*" >&2
}

SSHD_PID=""
RDIFFWEB_PID=""
SCHEDULER_PID=""
PAIRING_PID=""
SHUTTING_DOWN=0

shutdown_services() {
    local pids=()
    [[ -n "$SCHEDULER_PID" ]] && kill -0 "$SCHEDULER_PID" 2>/dev/null && pids+=("$SCHEDULER_PID")
    [[ -n "$PAIRING_PID" ]] && kill -0 "$PAIRING_PID" 2>/dev/null && pids+=("$PAIRING_PID")
    [[ -n "$RDIFFWEB_PID" ]] && kill -0 "$RDIFFWEB_PID" 2>/dev/null && pids+=("$RDIFFWEB_PID")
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
    log "INFO" "Shutdown signal received, stopping server services..."
    shutdown_services
    log "INFO" "Shutdown complete."
    exit 0
}

trap handle_signal SIGINT SIGTERM

AUTO_PAIRING="${AUTO_PAIRING:-true}"
BACKUPS_DIR="${BACKUPS_DIR:-/backups}"
RDIFFWEB_CONF_DIR="${RDIFFWEB_CONF_DIR:-/etc/rdiffweb}"
LOCK_DIR="${LOCK_DIR:-/var/lock/disasterman}"

# Load admin password from Docker secret file, environment variable, or persisted auto-generated password
ADMIN_PASSWORD_FILE="${ADMIN_PASSWORD_FILE:-/run/secrets/admin_password}"
AUTO_ADMIN_PASSWORD_FILE="${RDIFFWEB_CONF_DIR}/.admin_password"
if [[ -z "${ADMIN_PASSWORD:-}" && -s "$ADMIN_PASSWORD_FILE" ]]; then
    ADMIN_PASSWORD="$(tr -d '\r\n' < "$ADMIN_PASSWORD_FILE")"
elif [[ -z "${ADMIN_PASSWORD:-}" && -s "$AUTO_ADMIN_PASSWORD_FILE" ]]; then
    ADMIN_PASSWORD="$(tr -d '\r\n' < "$AUTO_ADMIN_PASSWORD_FILE")"
elif [[ -z "${ADMIN_PASSWORD:-}" && "$AUTO_PAIRING" == "true" ]]; then
    mkdir -p "$RDIFFWEB_CONF_DIR"
    ADMIN_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
    umask 077
    printf '%s\n' "$ADMIN_PASSWORD" > "$AUTO_ADMIN_PASSWORD_FILE"
    chmod 600 "$AUTO_ADMIN_PASSWORD_FILE"
    log "WARN" "No ADMIN_PASSWORD or ADMIN_PASSWORD_FILE provided; generated initial admin password (saved in '$AUTO_ADMIN_PASSWORD_FILE'): $ADMIN_PASSWORD"
fi
if [[ -z "${ADMIN_PASSWORD:-}" ]]; then
    log "ERROR" "ADMIN_PASSWORD or ADMIN_PASSWORD_FILE ('$ADMIN_PASSWORD_FILE') must be provided."
    exit 1
fi

# Load optional SMTP password from secret file if present
SMTP_PASSWORD_FILE="${SMTP_PASSWORD_FILE:-/run/secrets/smtp_password}"
if [[ -z "${SMTP_PASSWORD:-}" && -s "$SMTP_PASSWORD_FILE" ]]; then
    SMTP_PASSWORD="$(tr -d '\r\n' < "$SMTP_PASSWORD_FILE")"
fi

export ADMIN_USER="${ADMIN_USER:-admin}"
export HEADER_NAME="${HEADER_NAME:-DisasterMan}"
export DEFAULT_THEME="${DEFAULT_THEME:-orange}"
export EXTERNAL_URL="${EXTERNAL_URL:-}"
export LOG_LEVEL="${LOG_LEVEL:-INFO}"
export MAX_DEPTH="${MAX_DEPTH:-3}"
export SMTP_HOST="${SMTP_HOST:-${SMTP_SERVER:-}}"
export SMTP_ENCRYPTION="${SMTP_ENCRYPTION:-none}"
export SMTP_FROM="${SMTP_FROM:-}"
export SMTP_USERNAME="${SMTP_USERNAME:-}"
export EMAIL_NOTIFICATION_TIME="${EMAIL_NOTIFICATION_TIME:-23:00}"

# Supply secrets to rdiffweb via environment variables instead of writing them to rdw.conf
export RDIFFWEB_ADMIN_PASSWORD="$ADMIN_PASSWORD"
unset ADMIN_PASSWORD
if [[ -n "${SMTP_PASSWORD:-}" ]]; then
    export RDIFFWEB_EMAIL_PASSWORD="$SMTP_PASSWORD"
    unset SMTP_PASSWORD
fi

# Mode detection: pull (new), hybrid (transition), push (legacy)
SERVER_SSH_KEY_FILE="${SERVER_SSH_KEY_FILE:-/run/secrets/server_ssh_key}"
AGENT_KNOWN_HOSTS_FILE="${AGENT_KNOWN_HOSTS_FILE:-/run/secrets/agent_known_hosts}"
SSH_AUTHORIZED_KEY_FILE="${SSH_AUTHORIZED_KEY_FILE:-/run/secrets/agent_ssh_pub}"
SSH_HOST_KEY_FILE="${SSH_HOST_KEY_FILE:-/run/secrets/server_ssh_host_key}"
SSH_HOST_KEYS_DIR="${SSH_HOST_KEYS_DIR:-/etc/ssh/host_keys}"

has_pull_secrets=0
if [[ -s "$SERVER_SSH_KEY_FILE" || -s "$AGENT_KNOWN_HOSTS_FILE" ]]; then
    has_pull_secrets=1
fi

has_push_secrets=0
if [[ -s "$SSH_AUTHORIZED_KEY_FILE" ]]; then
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
            log "INFO" "No SSH secrets mounted and AUTO_PAIRING=true: starting in zero-secret pull mode."
        else
            log "ERROR" "No backup SSH secrets found. Mount '$SERVER_SSH_KEY_FILE' + '$AGENT_KNOWN_HOSTS_FILE' for pull mode (recommended), set AUTO_PAIRING=true for zero-secret mode, or mount '$SSH_AUTHORIZED_KEY_FILE' for legacy push mode."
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

export RESOLVED_MODE
log "INFO" "Server starting in '$RESOLVED_MODE' mode (configured BACKUP_MODE='$BACKUP_MODE', AUTO_PAIRING='$AUTO_PAIRING')."

if [[ "$RESOLVED_MODE" == "pull" ]]; then
    log "INFO" "Pure pull mode active: incoming SSH server (sshd) is disabled."
elif [[ "$RESOLVED_MODE" == "hybrid" ]]; then
    log "WARN" "Server is running in HYBRID migration mode (pull scheduler + legacy incoming sshd). Once all agents are migrated to pull, remove legacy push secrets (agent_ssh_pub, server_ssh_host_key) to disable incoming SSH."
elif [[ "$RESOLVED_MODE" == "push" ]]; then
    log "WARN" "Server is running in LEGACY PUSH compatibility mode. Migrate to pull mode by removing legacy push secrets (with AUTO_PAIRING=true) or mounting server_ssh_key and agent_known_hosts."
fi

# Determine runtime user for rdiffweb and pull scheduler (prefer unprivileged 'disasterman' when viable)
SERVER_RUN_USER="${SERVER_RUN_USER:-auto}"
EFFECTIVE_RUN_USER="root"

if [[ "$(id -u)" -ne 0 ]]; then
    EFFECTIVE_RUN_USER="$(id -un)"
elif [[ "$SERVER_RUN_USER" == "root" ]]; then
    EFFECTIVE_RUN_USER="root"
elif id -u disasterman >/dev/null 2>&1; then
    if [[ "$RESOLVED_MODE" == "pull" ]]; then
        if [[ "${CHOWN_ON_START:-false}" == "true" ]]; then
            log "INFO" "CHOWN_ON_START=true: updating ownership of '$BACKUPS_DIR' and '$RDIFFWEB_CONF_DIR' to 'disasterman'."
            chown -R disasterman:disasterman "$BACKUPS_DIR" "$RDIFFWEB_CONF_DIR" "$LOCK_DIR" 2>/dev/null || true
        fi
        mkdir -p "$BACKUPS_DIR" "$RDIFFWEB_CONF_DIR" "$LOCK_DIR"
        if setpriv --reuid="$(id -u disasterman)" --regid="$(id -g disasterman)" --clear-groups \
            test -w "$BACKUPS_DIR" -a -w "$RDIFFWEB_CONF_DIR" 2>/dev/null; then
            EFFECTIVE_RUN_USER="disasterman"
            chown -R disasterman:disasterman "$LOCK_DIR" 2>/dev/null || true
            log "INFO" "Running rdiffweb and pull scheduler as unprivileged user 'disasterman'."
        elif [[ "$SERVER_RUN_USER" == "disasterman" ]]; then
            log "ERROR" "SERVER_RUN_USER=disasterman requested, but '$BACKUPS_DIR' or '$RDIFFWEB_CONF_DIR' is not writable by user 'disasterman'. Set CHOWN_ON_START=true or adjust volume ownership."
            exit 1
        else
            log "WARN" "Existing '$BACKUPS_DIR' or '$RDIFFWEB_CONF_DIR' is not writable by unprivileged user 'disasterman'; keeping 'root' for backwards-compatible upgrade (set CHOWN_ON_START=true to migrate ownership)."
            EFFECTIVE_RUN_USER="root"
        fi
    else
        # Hybrid/push mode shares /backups with incoming root sshd
        EFFECTIVE_RUN_USER="root"
    fi
fi

run_as_effective_user() {
    if [[ "$(id -u)" -eq 0 && "$EFFECTIVE_RUN_USER" != "root" ]]; then
        local uid gid
        uid="$(id -u "$EFFECTIVE_RUN_USER")"
        gid="$(id -g "$EFFECTIVE_RUN_USER")"
        setpriv --reuid="$uid" --regid="$gid" --clear-groups "$@"
    else
        "$@"
    fi
}

ENABLE_PAIRING_SERVER=0

configure_pull_client() {
    export CRON_SCHEDULE="${CRON_SCHEDULE:-0 4 * * *}"
    local scheduler_bin="${PULL_SCHEDULER_BIN:-/usr/local/bin/pull_scheduler.py}"
    if ! python3 "$scheduler_bin" --validate; then
        log "ERROR" "Invalid CRON_SCHEDULE '$CRON_SCHEDULE'."
        exit 1
    fi

    local client_ssh_dir
    if [[ -n "${PULL_SSH_DIR:-}" ]]; then
        client_ssh_dir="$PULL_SSH_DIR"
    elif [[ "$EFFECTIVE_RUN_USER" == "root" ]]; then
        client_ssh_dir="/root/.ssh"
    else
        client_ssh_dir="/home/${EFFECTIVE_RUN_USER}/.ssh"
    fi

    export SERVER_SSH_IDENTITY_FILE="${client_ssh_dir}/server_key"
    export SERVER_SSH_PUB_FILE="${client_ssh_dir}/server_key.pub"
    export AGENT_KNOWN_HOSTS_DEST=""
    export AGENT_STRICT_HOST_KEY_CHECKING="yes"
    export AGENT_SERVICE="${AGENT_SERVICE:-agent}"
    export AGENT_DISCOVERY_HOST="${AGENT_DISCOVERY_HOST:-tasks.${AGENT_SERVICE}}"
    export AGENT_SSH_PORT="${AGENT_SSH_PORT:-2222}"
    export AGENT_SSH_USER="${AGENT_SSH_USER:-root}"
    export AGENT_HOST_KEY_ALIAS="${AGENT_HOST_KEY_ALIAS:-disasterman-agent}"
    export PAIRING_PORT="${PAIRING_PORT:-8081}"
    export PULL_LOCK_FILE="${PULL_LOCK_FILE:-${LOCK_DIR}/disasterman-pull.lock}"
    export NODE_LOCK_DIR="${NODE_LOCK_DIR:-${LOCK_DIR}}"
    export BACKUPS_DIR

    mkdir -p "$client_ssh_dir" "$LOCK_DIR"
    chmod 700 "$client_ssh_dir"

    if [[ -s "$SERVER_SSH_KEY_FILE" ]]; then
        install -m 600 "$SERVER_SSH_KEY_FILE" "$SERVER_SSH_IDENTITY_FILE"
        ssh-keygen -y -f "$SERVER_SSH_IDENTITY_FILE" > "$SERVER_SSH_PUB_FILE"
        chmod 644 "$SERVER_SSH_PUB_FILE"
        log "INFO" "Loaded server SSH private key from '$SERVER_SSH_KEY_FILE'."
    elif [[ "$AUTO_PAIRING" == "true" ]]; then
        local persist_ssh_dir="${SERVER_SSH_KEYS_DIR:-${RDIFFWEB_CONF_DIR}/ssh}"
        local persist_key="${persist_ssh_dir}/id_ed25519"
        mkdir -p "$persist_ssh_dir"
        chmod 700 "$persist_ssh_dir"
        if [[ ! -s "$persist_key" ]]; then
            log "INFO" "No SERVER_SSH_KEY_FILE mounted; generating persistent server ed25519 keypair in '$persist_ssh_dir'."
            ssh-keygen -t ed25519 -N "" -C "disasterman-server" -f "$persist_key" >/dev/null
        fi
        install -m 600 "$persist_key" "$SERVER_SSH_IDENTITY_FILE"
        if [[ -s "${persist_key}.pub" ]]; then
            install -m 644 "${persist_key}.pub" "$SERVER_SSH_PUB_FILE"
        else
            ssh-keygen -y -f "$SERVER_SSH_IDENTITY_FILE" > "$SERVER_SSH_PUB_FILE"
            chmod 644 "$SERVER_SSH_PUB_FILE"
        fi
        if [[ "$(id -u)" -eq 0 && "$EFFECTIVE_RUN_USER" != "root" ]]; then
            chown -R "$EFFECTIVE_RUN_USER":"$EFFECTIVE_RUN_USER" "$persist_ssh_dir"
        fi
    else
        log "ERROR" "Server SSH private key not found or empty at '$SERVER_SSH_KEY_FILE' (and AUTO_PAIRING is disabled)."
        exit 1
    fi

    if [[ -s "$AGENT_KNOWN_HOSTS_FILE" ]]; then
        AGENT_KNOWN_HOSTS_DEST="${client_ssh_dir}/agent_known_hosts"
        install -m 644 "$AGENT_KNOWN_HOSTS_FILE" "$AGENT_KNOWN_HOSTS_DEST"
        AGENT_STRICT_HOST_KEY_CHECKING="yes"
    elif [[ "$AUTO_PAIRING" == "true" ]]; then
        AGENT_KNOWN_HOSTS_DEST=""
        AGENT_STRICT_HOST_KEY_CHECKING="no"
        log "INFO" "No AGENT_KNOWN_HOSTS_FILE mounted; relying on encrypted Swarm overlay network so recreated/reinstalled nodes reconnect seamlessly."
    else
        log "ERROR" "Agent known_hosts file not found or empty at '$AGENT_KNOWN_HOSTS_FILE' (and AUTO_PAIRING is disabled)."
        exit 1
    fi

    if [[ "$AUTO_PAIRING" == "true" ]]; then
        ENABLE_PAIRING_SERVER=1
    fi

    if [[ "$(id -u)" -eq 0 && "$EFFECTIVE_RUN_USER" != "root" ]]; then
        chown -R "$EFFECTIVE_RUN_USER":"$EFFECTIVE_RUN_USER" "$client_ssh_dir" "$LOCK_DIR"
    fi

    log "INFO" "Configured pull SSH client (discovery='$AGENT_DISCOVERY_HOST', port=$AGENT_SSH_PORT, strictHostKeyChecking=$AGENT_STRICT_HOST_KEY_CHECKING, pairingServer=$ENABLE_PAIRING_SERVER, schedule='$CRON_SCHEDULE')."
}

configure_legacy_push_sshd() {
    local host_key_dest="${SSH_HOST_KEY_DEST:-/etc/ssh/ssh_host_key}"
    local ssh_dir="${SSH_DIR:-/root/.ssh}"
    local authorized_keys_dest="${ssh_dir}/authorized_keys"
    SSHD_CONFIG="${SSHD_CONFIG:-/etc/ssh/sshd_config.disasterman}"

    mkdir -p "$(dirname "$host_key_dest")"
    if [[ -s "$SSH_HOST_KEY_FILE" ]]; then
        install -m 600 "$SSH_HOST_KEY_FILE" "$host_key_dest"
        log "INFO" "Loaded legacy SSH host key from '$SSH_HOST_KEY_FILE'."
    else
        mkdir -p "$SSH_HOST_KEYS_DIR"
        chmod 700 "$SSH_HOST_KEYS_DIR"
        if [[ ! -s "$SSH_HOST_KEYS_DIR/ssh_host_ed25519_key" ]]; then
            log "WARN" "No SSH host key secret found; generating persistent ed25519 host key in '$SSH_HOST_KEYS_DIR'."
            ssh-keygen -t ed25519 -N "" -f "$SSH_HOST_KEYS_DIR/ssh_host_ed25519_key" >/dev/null
            log "INFO" "Generated server SSH host public key (add to server_known_hosts): $(cat "$SSH_HOST_KEYS_DIR/ssh_host_ed25519_key.pub")"
        fi
        install -m 600 "$SSH_HOST_KEYS_DIR/ssh_host_ed25519_key" "$host_key_dest"
    fi

    if [[ ! -s "$SSH_AUTHORIZED_KEY_FILE" ]]; then
        log "ERROR" "Authorized SSH public key not found or empty at '$SSH_AUTHORIZED_KEY_FILE'."
        exit 1
    fi

    local rdiff_restrict_flag
    if [[ "${SSH_ALLOW_RESTORE:-false}" == "true" ]]; then
        rdiff_restrict_flag="--restrict"
        log "WARN" "SSH_ALLOW_RESTORE=true: legacy agent key allowed read/write access under /backups."
    else
        rdiff_restrict_flag="--restrict-update-only"
    fi

    mkdir -p "$ssh_dir"
    chmod 700 "$ssh_dir"
    : > "$authorized_keys_dest"

    local key_count=0
    local line
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ -z "$line" || "$line" == \#* ]] && continue
        if [[ ! "$line" =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)[[:space:]] ]]; then
            log "ERROR" "Invalid SSH public key entry in '$SSH_AUTHORIZED_KEY_FILE'."
            exit 1
        fi
        printf 'command="/usr/bin/rdiff-backup --server %s /backups",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty %s\n' \
            "$rdiff_restrict_flag" "$line" >> "$authorized_keys_dest"
        key_count=$((key_count + 1))
    done < "$SSH_AUTHORIZED_KEY_FILE"

    if [[ "$key_count" -eq 0 ]]; then
        log "ERROR" "No valid SSH public keys found in '$SSH_AUTHORIZED_KEY_FILE'."
        exit 1
    fi
    chmod 600 "$authorized_keys_dest"
    log "INFO" "Configured $key_count legacy push SSH authorized key(s) ($rdiff_restrict_flag /backups)."

    mkdir -p "$(dirname "$SSHD_CONFIG")"
    cat > "$SSHD_CONFIG" <<EOF
Port 22
HostKey $host_key_dest
PubkeyAuthentication yes
AuthorizedKeysFile $authorized_keys_dest
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PermitRootLogin forced-commands-only
AllowUsers root
AllowTcpForwarding no
X11Forwarding no
AllowAgentForwarding no
PermitTunnel no
UsePAM no
Subsystem sftp internal-sftp
EOF
    chmod 600 "$SSHD_CONFIG"
}

ENABLE_PULL=0
ENABLE_LEGACY_SSHD=0

case "$RESOLVED_MODE" in
    pull)
        ENABLE_PULL=1
        configure_pull_client
        ;;
    hybrid)
        ENABLE_PULL=1
        ENABLE_LEGACY_SSHD=1
        configure_pull_client
        configure_legacy_push_sshd
        ;;
    push)
        ENABLE_LEGACY_SSHD=1
        configure_legacy_push_sshd
        ;;
esac

# Allow dry-run validation for automated tests
if [[ "${DRY_RUN_CONFIG_ONLY:-false}" == "true" ]]; then
    printf 'RESOLVED_MODE=%s\n' "$RESOLVED_MODE"
    printf 'ENABLE_PULL=%s\n' "$ENABLE_PULL"
    printf 'ENABLE_LEGACY_SSHD=%s\n' "$ENABLE_LEGACY_SSHD"
    printf 'ENABLE_PAIRING_SERVER=%s\n' "$ENABLE_PAIRING_SERVER"
    printf 'AGENT_STRICT_HOST_KEY_CHECKING=%s\n' "${AGENT_STRICT_HOST_KEY_CHECKING:-}"
    printf 'EFFECTIVE_RUN_USER=%s\n' "$EFFECTIVE_RUN_USER"
    exit 0
fi

log "INFO" "Rendering rdiffweb configuration..."
mkdir -p "$RDIFFWEB_CONF_DIR" "$BACKUPS_DIR"
RDW_CONF="${RDIFFWEB_CONF_DIR}/rdw.conf"
envsubst '$ADMIN_USER $HEADER_NAME $DEFAULT_THEME $EXTERNAL_URL $LOG_LEVEL $MAX_DEPTH $SMTP_HOST $SMTP_ENCRYPTION $SMTP_FROM $SMTP_USERNAME $EMAIL_NOTIFICATION_TIME' \
    < /rdw.conf.dist > "$RDW_CONF"
chmod 600 "$RDW_CONF"
if [[ "$(id -u)" -eq 0 && "$EFFECTIVE_RUN_USER" != "root" ]]; then
    chown "$EFFECTIVE_RUN_USER":"$EFFECTIVE_RUN_USER" "$RDW_CONF"
fi

log "INFO" "Validating rdiffweb configuration..."
if ! run_as_effective_user rdiffweb --test-config -f "$RDW_CONF"; then
    log "ERROR" "rdiffweb configuration validation failed."
    exit 1
fi

if [[ "$ENABLE_LEGACY_SSHD" -eq 1 ]]; then
    mkdir -p /run/sshd
    log "INFO" "Starting legacy incoming SSH server on port 22..."
    /usr/sbin/sshd -D -e -f "$SSHD_CONFIG" &
    SSHD_PID=$!
fi

start_and_wait_rdiffweb() {
    log "INFO" "Starting rdiffweb server..."
    run_as_effective_user rdiffweb -f "$RDW_CONF" &
    RDIFFWEB_PID=$!

    local timeout="${RDIFFWEB_START_TIMEOUT:-30}"
    log "INFO" "Waiting for rdiffweb to become ready (timeout: ${timeout}s)..."
    local i
    for ((i = 1; i <= timeout; i++)); do
        if ! kill -0 "$RDIFFWEB_PID" 2>/dev/null; then
            wait "$RDIFFWEB_PID" 2>/dev/null || true
            RDIFFWEB_PID=""
            return 1
        fi
        if [[ -n "$SSHD_PID" ]] && ! kill -0 "$SSHD_PID" 2>/dev/null; then
            log "ERROR" "sshd exited unexpectedly during startup."
            shutdown_services
            exit 1
        fi
        if curl -fsS --max-time 2 http://127.0.0.1:8080/login/ >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    return 2
}

RDW_DB="${RDIFFWEB_CONF_DIR}/rdw.db"
HAD_EXISTING_RDW_DB=0
[[ -f "$RDW_DB" ]] && HAD_EXISTING_RDW_DB=1

rdw_status=0
start_and_wait_rdiffweb || rdw_status=$?

if [[ "$rdw_status" -eq 1 && "$HAD_EXISTING_RDW_DB" -eq 1 ]]; then
    legacy_backup="${RDW_DB}.legacy.$(date -u +'%Y%m%dT%H%M%SZ').bak"
    log "WARN" "rdiffweb exited during startup with an existing database (likely legacy v1.x schema). Moving '$RDW_DB' to '$legacy_backup' and reinitializing cleanly from ADMIN_PASSWORD env var (backups in '$BACKUPS_DIR' are untouched)..."
    mv -f "$RDW_DB" "$legacy_backup"
    rdw_status=0
    start_and_wait_rdiffweb || rdw_status=$?
fi

if [[ "$rdw_status" -ne 0 ]]; then
    if [[ "$rdw_status" -eq 1 ]]; then
        log "ERROR" "rdiffweb exited unexpectedly during startup."
    else
        log "ERROR" "rdiffweb did not become ready within ${RDIFFWEB_START_TIMEOUT:-30}s."
    fi
    shutdown_services
    exit 1
fi

if [[ "$ENABLE_PAIRING_SERVER" -eq 1 ]]; then
    log "INFO" "Starting internal SSH public key pairing server on port ${PAIRING_PORT}..."
    run_as_effective_user python3 /usr/local/bin/pairing_server.py &
    PAIRING_PID=$!
fi

if [[ "$ENABLE_PULL" -eq 1 ]]; then
    log "INFO" "Starting pull backup scheduler..."
    run_as_effective_user python3 /usr/local/bin/pull_scheduler.py &
    SCHEDULER_PID=$!
fi

log "INFO" "Server initialization complete (mode=$RESOLVED_MODE, user=$EFFECTIVE_RUN_USER, rdiffweb PID=$RDIFFWEB_PID, pairing PID=${PAIRING_PID:-disabled}, scheduler PID=${SCHEDULER_PID:-disabled}, sshd PID=${SSHD_PID:-disabled})."

wait_pids=("$RDIFFWEB_PID")
[[ -n "$SSHD_PID" ]] && wait_pids+=("$SSHD_PID")
[[ -n "$PAIRING_PID" ]] && wait_pids+=("$PAIRING_PID")
[[ -n "$SCHEDULER_PID" ]] && wait_pids+=("$SCHEDULER_PID")

set +e
wait -n "${wait_pids[@]}"
exit_code=$?
set -e

if [[ "$SHUTTING_DOWN" -eq 1 ]]; then
    exit 0
fi

if [[ -n "$SSHD_PID" ]] && ! kill -0 "$SSHD_PID" 2>/dev/null; then
    log "ERROR" "sshd exited unexpectedly (status $exit_code); shutting down remaining services..."
elif ! kill -0 "$RDIFFWEB_PID" 2>/dev/null; then
    log "ERROR" "rdiffweb exited unexpectedly (status $exit_code); shutting down remaining services..."
elif [[ -n "$PAIRING_PID" ]] && ! kill -0 "$PAIRING_PID" 2>/dev/null; then
    log "ERROR" "pairing server exited unexpectedly (status $exit_code); shutting down remaining services..."
elif [[ -n "$SCHEDULER_PID" ]] && ! kill -0 "$SCHEDULER_PID" 2>/dev/null; then
    log "ERROR" "pull scheduler exited unexpectedly (status $exit_code); shutting down remaining services..."
fi

shutdown_services
exit "${exit_code:-1}"
