#!/usr/bin/env bash
set -euo pipefail

log() {
    local level="$1"
    shift
    printf '[%s] [%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$level" "$*" >&2
}

SSHD_PID=""
RDIFFWEB_PID=""
COOKIE_JAR=""

cleanup() {
    if [[ -n "$COOKIE_JAR" ]]; then
        rm -f "$COOKIE_JAR"
    fi
}

force_exit() {
    log "INFO" "Shutdown signal received, stopping server..."
    [[ -n "$RDIFFWEB_PID" ]] && kill "$RDIFFWEB_PID" 2>/dev/null || true
    [[ -n "$SSHD_PID" ]] && kill "$SSHD_PID" 2>/dev/null || true
    cleanup
    exit 0
}

trap force_exit SIGINT SIGTERM
trap cleanup EXIT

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

export HEADER_NAME="${HEADER_NAME:-DisasterMan}"
export SMTP_HOST="${SMTP_HOST:-}"
export SMTP_ENCRYPTION="${SMTP_ENCRYPTION:-}"
export SMTP_FROM="${SMTP_FROM:-}"
export SMTP_USERNAME="${SMTP_USERNAME:-}"
export SMTP_PASSWORD="${SMTP_PASSWORD:-}"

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

log "INFO" "Setting up rdiffweb configuration..."
mkdir -p /etc/rdiffweb /backups
envsubst '$HEADER_NAME $SMTP_HOST $SMTP_ENCRYPTION $SMTP_FROM $SMTP_USERNAME $SMTP_PASSWORD' < /rdw.conf.dist > /etc/rdiffweb/rdw.conf

log "INFO" "Starting SSH server..."
/usr/sbin/sshd -D -e -f "$SSHD_CONFIG" &
SSHD_PID=$!

log "INFO" "Starting rdiffweb GUI server..."
rdiffweb > /dev/null 2>&1 &
RDIFFWEB_PID=$!

log "INFO" "Waiting for rdiffweb to initialize..."
sleep 2

log "INFO" "Setting up admin user and repositories..."
PASSWORD_HASH="$(printf '%s' "$ADMIN_PASSWORD" | sha1sum | cut -f1 -d' ')"
sqlite3 /etc/rdiffweb/rdw.db "UPDATE users SET Password='${PASSWORD_HASH}', UserRoot='/backups';"

COOKIE_JAR="$(mktemp /tmp/rdiffweb-cookies.XXXXXX)"
curl -fsS --cookie-jar "$COOKIE_JAR" -F "login=admin" -F "password=$ADMIN_PASSWORD" http://127.0.0.1:8080/login > /dev/null
curl -fsS --cookie "$COOKIE_JAR" -F "action=update_repos" http://127.0.0.1:8080/prefs/general/ > /dev/null
rm -f "$COOKIE_JAR"
COOKIE_JAR=""

log "INFO" "Server initialization complete."

wait -n "$SSHD_PID" "$RDIFFWEB_PID"
