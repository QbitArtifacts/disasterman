#!/usr/bin/env bash
set -euo pipefail

log() {
    local level="$1"
    shift
    printf '[%s] [%s] [key-sync] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$level" "$*" >&2
}

SERVER="${SERVER:-disasterman}"
PAIRING_PORT="${PAIRING_PORT:-8081}"
PAIRING_URL="${PAIRING_URL:-http://${SERVER}:${PAIRING_PORT}/server.pub}"
AUTHORIZED_KEYS_DEST="${AUTHORIZED_KEYS_DEST:-/root/.ssh/authorized_keys_pull}"
AGENT_SSH_COMMAND="${AGENT_SSH_COMMAND:-/usr/local/bin/disasterman-ssh-command.sh}"
AGENT_SSH_USER="${AGENT_SSH_USER:-root}"
SERVER_PUBKEY_SYNC_INTERVAL="${SERVER_PUBKEY_SYNC_INTERVAL:-60}"
CURL_BIN="${CURL_BIN:-curl}"

CLUSTER_TOKEN="${CLUSTER_TOKEN:-}"
CLUSTER_TOKEN_FILE="${CLUSTER_TOKEN_FILE:-/run/secrets/cluster_token}"
if [[ -z "$CLUSTER_TOKEN" && -s "$CLUSTER_TOKEN_FILE" ]]; then
    CLUSTER_TOKEN="$(tr -d '\r\n' < "$CLUSTER_TOKEN_FILE")"
fi

is_valid_pubkey() {
    local line="$1"
    [[ "$line" =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)[[:space:]]+[A-Za-z0-9+/=]+([[:space:]].*)?$ ]]
}

sync_once() {
    local curl_args=(-fsS --max-time 10)
    if [[ -n "$CLUSTER_TOKEN" ]]; then
        curl_args+=(-H "X-DisasterMan-Token: ${CLUSTER_TOKEN}")
    fi

    local raw_keys=""
    if ! raw_keys="$("$CURL_BIN" "${curl_args[@]}" "$PAIRING_URL" 2>&1)"; then
        log "WARN" "Could not fetch server public key from '$PAIRING_URL': $raw_keys"
        return 1
    fi

    local dest_dir
    dest_dir="$(dirname "$AUTHORIZED_KEYS_DEST")"
    mkdir -p "$dest_dir"
    chmod 700 "$dest_dir"

    local tmp_file
    tmp_file="$(mktemp "${dest_dir}/.authorized_keys_pull.XXXXXX")"

    local key_count=0
    local line
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ -z "$line" || "$line" == \#* ]] && continue
        if ! is_valid_pubkey "$line"; then
            log "ERROR" "Received invalid SSH public key entry from '$PAIRING_URL'; refusing update."
            rm -f "$tmp_file"
            return 1
        fi
        printf 'command="%s",restrict,no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty %s\n' \
            "$AGENT_SSH_COMMAND" "$line" >> "$tmp_file"
        key_count=$((key_count + 1))
    done <<< "$raw_keys"

    if [[ "$key_count" -eq 0 ]]; then
        log "WARN" "No valid SSH public keys returned by '$PAIRING_URL'; keeping existing authorized_keys."
        rm -f "$tmp_file"
        return 1
    fi

    chmod 600 "$tmp_file"
    if [[ "$(id -u)" -eq 0 && "$AGENT_SSH_USER" != "root" ]]; then
        chown "$AGENT_SSH_USER":"$AGENT_SSH_USER" "$tmp_file"
    fi

    if [[ -f "$AUTHORIZED_KEYS_DEST" ]] && cmp -s "$tmp_file" "$AUTHORIZED_KEYS_DEST"; then
        rm -f "$tmp_file"
        return 0
    fi

    mv -f "$tmp_file" "$AUTHORIZED_KEYS_DEST"
    log "INFO" "Updated '$AUTHORIZED_KEYS_DEST' with $key_count server public key(s) from '$PAIRING_URL'."
    return 0
}

if [[ "${1:-}" == "--once" ]]; then
    sync_once
    exit $?
fi

if [[ ! "$SERVER_PUBKEY_SYNC_INTERVAL" =~ ^[0-9]+$ ]] || (( SERVER_PUBKEY_SYNC_INTERVAL < 5 )); then
    log "WARN" "Invalid SERVER_PUBKEY_SYNC_INTERVAL '$SERVER_PUBKEY_SYNC_INTERVAL'; defaulting to 60s."
    SERVER_PUBKEY_SYNC_INTERVAL=60
fi

log "INFO" "Starting periodic server public key sync from '$PAIRING_URL' every ${SERVER_PUBKEY_SYNC_INTERVAL}s."
while true; do
    sync_once || true
    sleep "$SERVER_PUBKEY_SYNC_INTERVAL"
done
