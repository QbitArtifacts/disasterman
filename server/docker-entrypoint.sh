#!/usr/bin/env bash
set -euo pipefail

log() {
    local level="$1"
    shift
    printf '[%s] [%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$level" "$*" >&2
}

SSHD_PID=""
RDIFFWEB_PID=""
SHUTTING_DOWN=0

shutdown_services() {
    local pids=()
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
    log "INFO" "Shutdown signal received, stopping SSH and rdiffweb..."
    shutdown_services
    log "INFO" "Shutdown complete."
    exit 0
}

trap handle_signal SIGINT SIGTERM

# Load admin password from Docker secret file or environment variable
ADMIN_PASSWORD_FILE="${ADMIN_PASSWORD_FILE:-/run/secrets/admin_password}"
if [[ -z "${ADMIN_PASSWORD:-}" && -s "$ADMIN_PASSWORD_FILE" ]]; then
    ADMIN_PASSWORD="$(tr -d '\r\n' < "$ADMIN_PASSWORD_FILE")"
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
export SMTP_HOST="${SMTP_HOST:-}"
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

# Configure SSH host key (injected secret or persistent directory)
SSH_HOST_KEY_FILE="${SSH_HOST_KEY_FILE:-/run/secrets/server_ssh_host_key}"
SSH_HOST_KEYS_DIR="${SSH_HOST_KEYS_DIR:-/etc/ssh/host_keys}"
SSH_HOST_KEY_DEST="/etc/ssh/ssh_host_key"

if [[ -s "$SSH_HOST_KEY_FILE" ]]; then
    install -m 600 "$SSH_HOST_KEY_FILE" "$SSH_HOST_KEY_DEST"
    log "INFO" "Loaded SSH host key from '$SSH_HOST_KEY_FILE'."
else
    mkdir -p "$SSH_HOST_KEYS_DIR"
    chmod 700 "$SSH_HOST_KEYS_DIR"
    if [[ ! -s "$SSH_HOST_KEYS_DIR/ssh_host_ed25519_key" ]]; then
        log "WARN" "No SSH host key secret found; generating persistent ed25519 host key in '$SSH_HOST_KEYS_DIR'."
        ssh-keygen -t ed25519 -N "" -f "$SSH_HOST_KEYS_DIR/ssh_host_ed25519_key" >/dev/null
        log "INFO" "Generated server SSH host public key (add to server_known_hosts): $(cat "$SSH_HOST_KEYS_DIR/ssh_host_ed25519_key.pub")"
    fi
    install -m 600 "$SSH_HOST_KEYS_DIR/ssh_host_ed25519_key" "$SSH_HOST_KEY_DEST"
fi

# Configure restricted authorized_keys from runtime secret/file
SSH_AUTHORIZED_KEY_FILE="${SSH_AUTHORIZED_KEY_FILE:-/run/secrets/agent_ssh_pub}"
SSH_DIR="${SSH_DIR:-/root/.ssh}"
AUTHORIZED_KEYS_DEST="${SSH_DIR}/authorized_keys"

if [[ ! -s "$SSH_AUTHORIZED_KEY_FILE" ]]; then
    log "ERROR" "Authorized SSH public key not found or empty at '$SSH_AUTHORIZED_KEY_FILE'."
    exit 1
fi

if [[ "${SSH_ALLOW_RESTORE:-false}" == "true" ]]; then
    RDIFF_RESTRICT_FLAG="--restrict"
    log "WARN" "SSH_ALLOW_RESTORE=true: agent key allowed read/write access under /backups."
else
    RDIFF_RESTRICT_FLAG="--restrict-update-only"
fi

mkdir -p "$SSH_DIR"
chmod 700 "$SSH_DIR"
: > "$AUTHORIZED_KEYS_DEST"

key_count=0
while IFS= read -r line || [[ -n "$line" ]]; do
    # Strip trailing CR and skip blank/comment lines
    line="${line%$'\r'}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    if [[ ! "$line" =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)[[:space:]] ]]; then
        log "ERROR" "Invalid SSH public key entry in '$SSH_AUTHORIZED_KEY_FILE'."
        exit 1
    fi
    printf 'command="/usr/bin/rdiff-backup --server %s /backups",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty %s\n' \
        "$RDIFF_RESTRICT_FLAG" "$line" >> "$AUTHORIZED_KEYS_DEST"
    key_count=$((key_count + 1))
done < "$SSH_AUTHORIZED_KEY_FILE"

if [[ "$key_count" -eq 0 ]]; then
    log "ERROR" "No valid SSH public keys found in '$SSH_AUTHORIZED_KEY_FILE'."
    exit 1
fi
chmod 600 "$AUTHORIZED_KEYS_DEST"
log "INFO" "Configured $key_count restricted SSH authorized key(s) ($RDIFF_RESTRICT_FLAG /backups)."

# Write hardened sshd configuration
SSHD_CONFIG="/etc/ssh/sshd_config.disasterman"
cat > "$SSHD_CONFIG" <<EOF
Port 22
HostKey $SSH_HOST_KEY_DEST
PubkeyAuthentication yes
AuthorizedKeysFile $AUTHORIZED_KEYS_DEST
PasswordAuthentication no
ChallengeResponseAuthentication no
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

log "INFO" "Rendering rdiffweb configuration..."
mkdir -p /etc/rdiffweb /backups
envsubst '$ADMIN_USER $HEADER_NAME $DEFAULT_THEME $EXTERNAL_URL $LOG_LEVEL $MAX_DEPTH $SMTP_HOST $SMTP_ENCRYPTION $SMTP_FROM $SMTP_USERNAME $EMAIL_NOTIFICATION_TIME' \
    < /rdw.conf.dist > /etc/rdiffweb/rdw.conf
chmod 600 /etc/rdiffweb/rdw.conf

log "INFO" "Validating rdiffweb configuration..."
if ! rdiffweb --test-config -f /etc/rdiffweb/rdw.conf; then
    log "ERROR" "rdiffweb configuration validation failed."
    exit 1
fi

log "INFO" "Starting SSH server..."
/usr/sbin/sshd -D -e -f "$SSHD_CONFIG" &
SSHD_PID=$!

log "INFO" "Starting rdiffweb server..."
rdiffweb -f /etc/rdiffweb/rdw.conf &
RDIFFWEB_PID=$!

RDIFFWEB_START_TIMEOUT="${RDIFFWEB_START_TIMEOUT:-30}"
log "INFO" "Waiting for rdiffweb to become ready (timeout: ${RDIFFWEB_START_TIMEOUT}s)..."
ready=0
for ((i = 1; i <= RDIFFWEB_START_TIMEOUT; i++)); do
    if ! kill -0 "$RDIFFWEB_PID" 2>/dev/null; then
        log "ERROR" "rdiffweb exited unexpectedly during startup."
        shutdown_services
        exit 1
    fi
    if ! kill -0 "$SSHD_PID" 2>/dev/null; then
        log "ERROR" "sshd exited unexpectedly during startup."
        shutdown_services
        exit 1
    fi
    if curl -fsS --max-time 2 http://127.0.0.1:8080/login/ >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 1
done

if [[ "$ready" -ne 1 ]]; then
    log "ERROR" "rdiffweb did not become ready within ${RDIFFWEB_START_TIMEOUT}s."
    shutdown_services
    exit 1
fi

log "INFO" "Server initialization complete (sshd PID=$SSHD_PID, rdiffweb PID=$RDIFFWEB_PID)."

set +e
wait -n "$SSHD_PID" "$RDIFFWEB_PID"
exit_code=$?
set -e

if [[ "$SHUTTING_DOWN" -eq 1 ]]; then
    exit 0
fi

if ! kill -0 "$SSHD_PID" 2>/dev/null; then
    log "ERROR" "sshd exited unexpectedly (status $exit_code); shutting down rdiffweb..."
elif ! kill -0 "$RDIFFWEB_PID" 2>/dev/null; then
    log "ERROR" "rdiffweb exited unexpectedly (status $exit_code); shutting down sshd..."
fi

shutdown_services
exit "${exit_code:-1}"
